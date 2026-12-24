"""
Motet - Tenant Compute Domain Catalog

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Control-plane catalog of tenant compute domains. A domain is the unit of
    compute isolation for one tenant: a dedicated worker pool, a dedicated
    function-discovery catalog (``{tenant}:fd:`` + tenant manifest), and its
    own MCP server seats. Seat wakes, bundle deploy targeting, and rate
    limiting all read this one catalog.

    Routing does not read it: a product tenant's commands run only on
    workers advertising ``assigned_tenant_id == tenant`` (its seats) and
    never spill onto the platform pool or another tenant, record or not. A
    record is what makes a routing failure demand for the tenant's seats
    (``tenant_domain_is_enforced``, read by the wake). The catalog tenant
    ``platform`` is operator work (same slug as the worker assignment), not
    a product compute domain.

Dependencies:
    - motet.core.tenancy.tenant_catalog_record: the record (Postgres)
    - motet.core.tenancy.tenant_projection: the write-through projection
    - motet.core.distributed.redis_manager: get_sync_redis_client
    - motet.core.distributed.tenant_keys: tenant key construction and validation
    - structlog: structured logging

Usage:
    from motet.core.tenancy.tenant_domains import (
        TenantDomainRegistry, get_tenant_domain, tenant_domain_is_enforced,
    )

    registry = TenantDomainRegistry()
    registry.upsert_domain(tenant_id="acme", tier="standard",
                           desired_workers=2, slots_per_worker=100)
    registry.set_status("acme", "ready")
    registry.set_plan("acme", tier="pro", seat_budget_gib=32)  # only the plan moves

    domain = get_tenant_domain("acme")          # cached read (router hot path)
    enforced = tenant_domain_is_enforced("acme")  # True → a routing failure wakes acme's seats

Notes:
    - The record is ``catalog.tenant_domains``; writes go there first (only
      the API, the platform worker and vault-init write), then
      ``tenant_projection`` projects ``{tenant}:tenant:domain`` and the
      tenant's membership of ``motet:tenant:index``; every reader (a seat
      reading its own domain, the routers and idle release walking the
      index) reads the projection. The platform worker's reconcile rebuilds
      a projection Valkey lost.
    - ``catalog_version`` is derived (the discovery catalog materialized for
      the tenant) and lives only in Valkey, ``{tenant}:tenant:catalog_version``,
      written by whichever platform process materializes the catalog.
    - A stored record is read by field name: a key the record does not
      name is ignored, and the next ``upsert_domain`` writes the record
      without it.
    - ``requests_per_minute`` is the tenant-aggregate API rate limit for the
      tier; 0 disables the aggregate check.
    - Cached reads have a short TTL (``MOTET_TENANT_DOMAIN_CACHE_SECONDS``,
      default 15s) so routing does not hit Redis per decision.
      ``get_tenant_domain`` answers None for a failed lookup (logged at
      error); ``get_tenant_domain_or_raise`` raises
      ``TenantDomainLookupFailed`` instead, for callers that must never
      read a failed lookup as "no domain". A tenant whose Valkey answers
      ``ASLEEP`` (a page over tenants while it sleeps or is going to sleep)
      is answered from its stored record, logged at info.
    - Workspace storage (``effective_workspace_storage_bytes``): the
      operator's plan (``workspace_storage_gib``, else
      ``MOTET_WORKSPACE_STORAGE_GIB``, 20) or the tenant admin's lower
      limit (``set_workspace_storage_limit``). ``ensure_workspace_seat``
      refuses a new kept workspace once the tenant's kept workspaces use it.
    - A person's own workspace is kept unused at most
      ``effective_own_workspace_retire_max_days``: the tenant admin's
      ``workspace_retire_max_days`` (``set_workspace_retire_max``), else
      ``MOTET_OWN_WORKSPACE_RETIRE_MAX_DAYS`` (365).
    - Keeping a workspace running (``seats.keep_awake``): on for the
      tenant's people unless its admin turned it off (``keep_awake_enabled``),
      for at most ``effective_keep_awake_cap_seconds``: the admin's
      ``keep_awake_cap_hours`` (``set_keep_awake``), else 8 hours, never
      past the platform's 24.
    - Audit retention (``effective_audit_retention_days``): the tenant's
      ``audit_retention_days``, which its admin sets (``set_audit_retention``,
      30 days to ``MOTET_AUDIT_RETENTION_MAX_DAYS``) as the operator can at
      provisioning, else ``MOTET_AUDIT_RETENTION_DAYS`` (365).
    - Seat budget: the class memory the tenant's running seats may hold at
      once. The operator's plan (``seat_budget_gib``, else the tier's
      ``MOTET_SEAT_BUDGET_GIB_BY_TIER``, 16) or the tenant admin's lower
      limit (``set_seat_budget_limit``); read through
      ``motet.core.distributed.seats.seat_budget``.
    - Schedule caps: how many schedules that can still fire a person and
      the organization may have. The operator's plan
      (``schedules_per_person``, ``schedules_per_organization``, else 50
      and 2,000) or the tenant admin's lower limits
      (``set_schedule_limits``); read through
      ``motet.core.orchestration.scheduling.caps``.
    - The plan (``tier``, ``seat_budget_gib``, ``max_size_class``,
      ``max_package_seats``, the schedule caps) is set at provision or changed alone with
      ``set_plan`` (the operator's plan editor), which leaves every other
      field as it is, refuses a seat budget below the seats that always
      run, and clears an admin's limit the new plan falls under.
      ``stored_domains`` reads domains from the record for a listing that
      must not wake a sleeping tenant (the operator's Plan column).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import structlog

from motet.core.distributed.redis_manager import get_sync_redis_client
from motet.core.distributed.tenant_keys import (
    normalize_tenant_id,
    is_usable_tenant_id,
    smembers_ids,
    tenant_key,
)
from motet.core.tenancy.tenant_catalog_record import TenantCatalogRecord, get_tenant_catalog_record
from motet.core.tenancy.tenant_projection import DOMAIN_LOGICAL, TENANT_INDEX_KEY, project_tenant
from motet.core.utils.env import env_float, env_int
from motet.core.utils.redis_decode import decode_bytes, normalize_redis_str_mapping
from motet.core.utils.timestamps import utcnow_iso

logger = structlog.get_logger(__name__)

REDIS_CLIENT_ID = "tenant_domains"
CATALOG_VERSION_LOGICAL = "tenant:catalog_version"

DOMAIN_STATUSES = frozenset({"provisioning", "ready", "suspended"})

# Assignment sentinels used by worker routing; a tenant must never be able to
# claim one of these as its id.
_RESERVED_DOMAIN_IDS = frozenset({"platform", "unassigned", "default"})

DEFAULT_SLOTS_PER_WORKER = 100


@dataclass(frozen=True)
class TenantDomainRecord:
    """Compute-domain state for one tenant."""

    tenant_id: str
    status: str = "provisioning"
    tier: str = "standard"
    desired_workers: int = 1
    slots_per_worker: int = DEFAULT_SLOTS_PER_WORKER
    requests_per_minute: int = 0
    catalog_version: int = 0
    # How many media seats (the core.media component) the tenant runs when
    # media work arrives; capped by MOTET_MAX_MEDIA_SEATS_PER_TENANT.
    media_seats: int = 1
    # Idle policy (ADR-0154): seconds a tenant's seats may sit with no
    # command in flight before the lifecycle worker releases them (workers
    # hibernated or parked, then its side seats). 0 means the platform default
    # (MOTET_TENANT_IDLE_TTL_SECONDS); a negative value means never, the
    # always-warm case.
    idle_ttl_seconds: int = 0
    # Command audit record retention in days for this tenant's rows; 0 means
    # the platform default (MOTET_AUDIT_RETENTION_DAYS). Held between 30 days
    # and the operator maximum (MOTET_AUDIT_RETENTION_MAX_DAYS).
    audit_retention_days: int = 0
    # Seat log retention in days for this tenant's tenant channel (ADR-0160);
    # 0 means the platform default (MOTET_SEAT_LOG_RETENTION_DAYS, 14). Held
    # between 3 and 90 days.
    seat_log_retention_days: int = 0
    # User grants for this tenant (ADR-0158): "off" | "log" | "enforce", or
    # "" for the platform default (MOTET_USER_GRANT_MODE), so enforcement can
    # roll out tenant by tenant.
    user_grant_mode: str = ""
    # Workspace storage: the bytes the tenant's kept workspace volumes may
    # use, in GiB. ``workspace_storage_gib`` is the operator's plan (0 = the
    # platform default, MOTET_WORKSPACE_STORAGE_GIB); the tenant admin may
    # lower it with ``workspace_storage_limit_gib`` (0 = no lower limit).
    workspace_storage_gib: int = 0
    workspace_storage_limit_gib: int = 0
    # The most days a person's own workspace may be kept unused, set by the
    # tenant admin (0 = the platform's, MOTET_OWN_WORKSPACE_RETIRE_MAX_DAYS).
    workspace_retire_max_days: int = 0
    # Whether the tenant's people may keep a chat's workspace running while
    # the rest of the tenant sleeps (on by default), and for at most how many
    # hours (0 = the default, 8; at most the platform's 24). The tenant
    # admin's (``set_keep_awake``); ``motet.core.distributed.seats.keep_awake``.
    keep_awake_enabled: bool = True
    keep_awake_cap_hours: int = 0
    # The operator's plan: the tenant's own Valkey never sleeps, however
    # quiet the tenant is (its seats still start on demand and are released
    # by the idle policy). Off by default; ``operator`` is seeded with it on.
    valkey_keep_awake: bool = False
    # The operator's plan caps on what an organization may choose for a
    # package's seats: the largest size class ("" = the tier's,
    # MOTET_PLAN_MAX_SIZE_CLASS) and the most seats per package (0 = the
    # tier's, MOTET_PLAN_MAX_PACKAGE_SEATS). ``motet.core.bundles.seat_settings``.
    max_size_class: str = ""
    max_package_seats: int = 0
    # The seat budget: the class memory the tenant's running seats may hold
    # at once, in GiB. ``seat_budget_gib`` is the operator's plan (0 = the
    # tier's, MOTET_SEAT_BUDGET_GIB_BY_TIER); the tenant admin may lower it
    # with ``seat_budget_limit_gib`` (0 = no lower limit).
    # ``motet.core.distributed.seats.seat_budget``.
    seat_budget_gib: int = 0
    seat_budget_limit_gib: int = 0
    # How many schedules that can still fire a person and the organization may have.
    # ``schedules_per_person`` / ``schedules_per_organization`` are the operator's plan (0 = the
    # platform's, 50 and 2,000); the tenant admin may lower either with ``..._limit`` (None = no lower
    # limit; 0 = no schedules). ``motet.core.orchestration.scheduling.caps``.
    schedules_per_person: int = 0
    schedules_per_organization: int = 0
    schedules_per_person_limit: Optional[int] = None
    schedules_per_organization_limit: Optional[int] = None
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "status": self.status,
            "tier": self.tier,
            "desired_workers": self.desired_workers,
            "slots_per_worker": self.slots_per_worker,
            "requests_per_minute": self.requests_per_minute,
            "catalog_version": self.catalog_version,
            "media_seats": self.media_seats,
            "idle_ttl_seconds": self.idle_ttl_seconds,
            "audit_retention_days": self.audit_retention_days,
            "seat_log_retention_days": self.seat_log_retention_days,
            "user_grant_mode": self.user_grant_mode,
            "workspace_storage_gib": self.workspace_storage_gib,
            "workspace_storage_limit_gib": self.workspace_storage_limit_gib,
            "workspace_retire_max_days": self.workspace_retire_max_days,
            "keep_awake_enabled": self.keep_awake_enabled,
            "keep_awake_cap_hours": self.keep_awake_cap_hours,
            "valkey_keep_awake": self.valkey_keep_awake,
            "max_size_class": self.max_size_class,
            "max_package_seats": self.max_package_seats,
            "seat_budget_gib": self.seat_budget_gib,
            "seat_budget_limit_gib": self.seat_budget_limit_gib,
            "schedules_per_person": self.schedules_per_person,
            "schedules_per_organization": self.schedules_per_organization,
            "schedules_per_person_limit": self.schedules_per_person_limit,
            "schedules_per_organization_limit": self.schedules_per_organization_limit,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _normalize_max_size_class(value: str) -> str:
    """An operator's largest package class for a tenant ("" for the tier's); refuses a name that is not a package class."""
    from motet_sdk.seat_resources import PACKAGE_SIZE_CLASSES

    size = str(value or "").strip().lower()
    if size and size not in PACKAGE_SIZE_CLASSES:
        raise TenantDomainValidationError(
            f"Invalid max_size_class: {value!r}. Must be one of {', '.join(PACKAGE_SIZE_CLASSES)}, or empty for the tier's"
        )
    return size


_TIER_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")


def _normalize_tier(value: str) -> str:
    """An operator's tier name; refuses an empty one or one the ``tier=value`` plan settings could not name."""
    tier = str(value or "").strip()
    if not tier or len(tier) > 32 or not set(tier) <= _TIER_CHARS:
        raise TenantDomainValidationError(
            f"Invalid tier: {value!r}. A tier is 1-32 letters, digits, '_', '.' or '-'")
    return tier


@dataclass(frozen=True)
class PlanChange:
    """The domain after a plan change, and the admin's seat budget limit it cleared (0 when none)."""

    record: TenantDomainRecord
    limit_cleared_gib: int = 0
    #: The admin's schedule limits the new plan's caps fell under, cleared (field name to the limit it was).
    schedule_limits_cleared: Dict[str, int] = field(default_factory=dict)


IDLE_TTL_NEVER = -1
DEFAULT_IDLE_TTL_SECONDS = 1800


def _normalize_idle_ttl(value: int) -> int:
    """0 = platform default; any negative = never (stored as -1)."""
    return IDLE_TTL_NEVER if value < 0 else value


def platform_idle_ttl_seconds() -> int:
    """The idle TTL a record with ``idle_ttl_seconds == 0`` gets: MOTET_TENANT_IDLE_TTL_SECONDS (default 1800; 0 disables the sweep platform-wide)."""
    return max(0, env_int("MOTET_TENANT_IDLE_TTL_SECONDS", DEFAULT_IDLE_TTL_SECONDS))


def effective_idle_ttl_seconds(record: "TenantDomainRecord") -> Optional[int]:
    """Seconds of quiet before the sweep releases this tenant's seats; None means never."""
    ttl = int(getattr(record, "idle_ttl_seconds", 0) or 0)
    if ttl < 0:
        return None
    if ttl == 0:
        ttl = platform_idle_ttl_seconds()
    return ttl if ttl > 0 else None


DEFAULT_AUDIT_RETENTION_DAYS = 365
DEFAULT_AUDIT_RETENTION_MAX_DAYS = 730
MIN_AUDIT_RETENTION_DAYS = 30


def max_audit_retention_days() -> int:
    """The operator's ceiling (MOTET_AUDIT_RETENTION_MAX_DAYS, default 730); never below the 30-day floor."""
    return max(MIN_AUDIT_RETENTION_DAYS, env_int("MOTET_AUDIT_RETENTION_MAX_DAYS", DEFAULT_AUDIT_RETENTION_MAX_DAYS))


def platform_audit_retention_days() -> int:
    """The platform's default (MOTET_AUDIT_RETENTION_DAYS, 365), held within [30, max]."""
    days = env_int("MOTET_AUDIT_RETENTION_DAYS", DEFAULT_AUDIT_RETENTION_DAYS)
    return min(max(days, MIN_AUDIT_RETENTION_DAYS), max_audit_retention_days())


def effective_audit_retention_days(record: Optional["TenantDomainRecord"]) -> int:
    """Days this tenant's audit rows are kept: its own setting or the platform default, held within [30, max]."""
    days = int(getattr(record, "audit_retention_days", 0) or 0) if record is not None else 0
    if days <= 0:
        return platform_audit_retention_days()
    return min(max(days, MIN_AUDIT_RETENTION_DAYS), max_audit_retention_days())


DEFAULT_WORKSPACE_STORAGE_GIB = 20


def platform_workspace_storage_gib() -> int:
    """The workspace storage a plan with none gets: MOTET_WORKSPACE_STORAGE_GIB (default 20)."""
    return max(1, env_int("MOTET_WORKSPACE_STORAGE_GIB", DEFAULT_WORKSPACE_STORAGE_GIB))


def workspace_storage_plan_gib(record: Optional["TenantDomainRecord"]) -> int:
    """The operator's plan for this tenant's workspace storage, in GiB: its own, else the platform default."""
    plan = int(getattr(record, "workspace_storage_gib", 0) or 0) if record is not None else 0
    return plan if plan > 0 else platform_workspace_storage_gib()


def effective_workspace_storage_bytes(record: Optional["TenantDomainRecord"]) -> int:
    """The bytes this tenant's kept workspace volumes may use: the plan, or the tenant admin's lower limit."""
    plan = workspace_storage_plan_gib(record)
    limit = int(getattr(record, "workspace_storage_limit_gib", 0) or 0) if record is not None else 0
    return (min(limit, plan) if limit > 0 else plan) << 30


#: How long a person may keep a workspace running by default, and the most any organization may allow: the user
#: grant chain's day, the longest a held sign-in is renewed for.
DEFAULT_KEEP_AWAKE_CAP_HOURS = 8
KEEP_AWAKE_CEILING_HOURS = 24


def effective_keep_awake_cap_seconds(record: Optional["TenantDomainRecord"]) -> int:
    """The longest one keep-awake of this tenant's lasts: its admin's hours, else the default, at most the ceiling."""
    hours = int(getattr(record, "keep_awake_cap_hours", 0) or 0) if record is not None else 0
    return min(hours if hours > 0 else DEFAULT_KEEP_AWAKE_CAP_HOURS, KEEP_AWAKE_CEILING_HOURS) * 3600


def keep_awake_enabled(record: Optional["TenantDomainRecord"]) -> bool:
    """Whether this tenant's people may keep a workspace running (on unless its admin turned it off)."""
    return bool(getattr(record, "keep_awake_enabled", True)) if record is not None else True


DEFAULT_OWN_WORKSPACE_RETIRE_MAX_DAYS = 365


def platform_own_workspace_retire_max_days() -> int:
    """The most days a person's own workspace is kept unused where the tenant admin set none (default 365)."""
    return max(1, env_int("MOTET_OWN_WORKSPACE_RETIRE_MAX_DAYS", DEFAULT_OWN_WORKSPACE_RETIRE_MAX_DAYS))


def effective_own_workspace_retire_max_days(record: Optional["TenantDomainRecord"]) -> int:
    """The most days this tenant's people may keep their own workspaces unused: its admin's maximum, else the platform's."""
    platform = platform_own_workspace_retire_max_days()
    admin = int(getattr(record, "workspace_retire_max_days", 0) or 0) if record is not None else 0
    return min(admin, platform) if admin > 0 else platform


_GRANT_MODES = ("off", "log", "enforce")


def _normalize_grant_mode(value: Any, *, strict: bool = False) -> str:
    """A tenant's user grant mode: one of off / log / enforce, or "" for the platform default."""
    mode = str(value or "").strip().lower()
    if mode in _GRANT_MODES or mode == "":
        return mode
    if strict:
        raise TenantDomainValidationError(f"Invalid user_grant_mode: {value!r}. Must be one of {list(_GRANT_MODES)} or empty")
    return ""


def tenant_user_grant_mode(tenant_id: Optional[str]) -> str:
    """The tenant's own user grant mode, "" when it has none (or no domain): the cached read path."""
    record, _failed = _lookup_domain(tenant_id)
    return str(getattr(record, "user_grant_mode", "") or "") if record is not None else ""


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _optional_count(value: Any) -> Optional[int]:
    """A stored count that may be unset: None for "" or nothing, else the count (never below 0)."""
    text = str(value if value is not None else "").strip()
    return max(_to_int(text, 0), 0) if text else None


class TenantDomainValidationError(ValueError):
    """Invalid tenant id, status, or tier payload."""


def normalize_domain_tenant_id(tenant_id: str) -> str:
    """
    Validate and normalize a tenant id for compute-domain use.

    Enforces the catalog slug pattern (lowercase, 1-63 chars) and rejects the
    routing assignment sentinels ``platform`` / ``unassigned`` / ``default``
    in addition to the shared-prefix reserved ids.

    Raises:
        TenantDomainValidationError: when the id is not a usable catalog slug.
    """
    tid = normalize_tenant_id(tenant_id)
    if not is_usable_tenant_id(tid) or tid in _RESERVED_DOMAIN_IDS:
        raise TenantDomainValidationError(
            f"Invalid tenant id for compute domain: {tenant_id!r}"
        )
    from motet.core.tenancy.tenant_registry import TenantRegistryError, validate_catalog_id

    try:
        return validate_catalog_id(tid, field_name="tenant_id")
    except (ValueError, TenantRegistryError) as e:
        raise TenantDomainValidationError(str(e)) from e


class TenantDomainRegistry:
    """Tenant compute domains: the record in Postgres, read from the Valkey projection."""

    def __init__(self, redis_client: Optional[Any] = None, record: Optional[TenantCatalogRecord] = None) -> None:
        self._r = redis_client if redis_client is not None else get_sync_redis_client(REDIS_CLIENT_ID)
        self._record = record

    @property
    def record(self) -> TenantCatalogRecord:
        return self._record if self._record is not None else get_tenant_catalog_record()

    def _domain_key(self, tenant_id: str) -> str:
        return tenant_key(tenant_id, DOMAIN_LOGICAL)

    def _catalog_version_key(self, tenant_id: str) -> str:
        return tenant_key(tenant_id, CATALOG_VERSION_LOGICAL)

    @staticmethod
    def _validate_tenant_id(tenant_id: str) -> str:
        return normalize_domain_tenant_id(tenant_id)

    def _record_from_hash(self, tid: str, data: Dict[str, Any], catalog_version: Any = None) -> Optional[TenantDomainRecord]:
        normalized = normalize_redis_str_mapping(data)
        if not normalized.get("tenant_id"):
            return None
        return TenantDomainRecord(
            tenant_id=str(normalized.get("tenant_id") or tid),
            status=str(normalized.get("status") or "provisioning"),
            tier=str(normalized.get("tier") or "standard"),
            desired_workers=_to_int(normalized.get("desired_workers"), 1),
            slots_per_worker=_to_int(normalized.get("slots_per_worker"), DEFAULT_SLOTS_PER_WORKER),
            requests_per_minute=_to_int(normalized.get("requests_per_minute"), 0),
            catalog_version=_to_int(decode_bytes(catalog_version), 0),
            media_seats=max(_to_int(normalized.get("media_seats"), 1), 1),
            idle_ttl_seconds=_normalize_idle_ttl(_to_int(normalized.get("idle_ttl_seconds"), 0)),
            audit_retention_days=max(_to_int(normalized.get("audit_retention_days"), 0), 0),
            seat_log_retention_days=max(_to_int(normalized.get("seat_log_retention_days"), 0), 0),
            user_grant_mode=_normalize_grant_mode(normalized.get("user_grant_mode")),
            workspace_storage_gib=max(_to_int(normalized.get("workspace_storage_gib"), 0), 0),
            workspace_storage_limit_gib=max(_to_int(normalized.get("workspace_storage_limit_gib"), 0), 0),
            workspace_retire_max_days=max(_to_int(normalized.get("workspace_retire_max_days"), 0), 0),
            keep_awake_enabled=str(normalized.get("keep_awake_enabled") or "").lower() != "false",
            keep_awake_cap_hours=max(_to_int(normalized.get("keep_awake_cap_hours"), 0), 0),
            valkey_keep_awake=str(normalized.get("valkey_keep_awake") or "").lower() == "true",
            max_size_class=str(normalized.get("max_size_class") or ""),
            max_package_seats=max(_to_int(normalized.get("max_package_seats"), 0), 0),
            seat_budget_gib=max(_to_int(normalized.get("seat_budget_gib"), 0), 0),
            seat_budget_limit_gib=max(_to_int(normalized.get("seat_budget_limit_gib"), 0), 0),
            schedules_per_person=max(_to_int(normalized.get("schedules_per_person"), 0), 0),
            schedules_per_organization=max(_to_int(normalized.get("schedules_per_organization"), 0), 0),
            schedules_per_person_limit=_optional_count(normalized.get("schedules_per_person_limit")),
            schedules_per_organization_limit=_optional_count(normalized.get("schedules_per_organization_limit")),
            created_at=str(normalized.get("created_at") or ""),
            updated_at=str(normalized.get("updated_at") or ""),
        )

    def get_domain(self, tenant_id: str) -> Optional[TenantDomainRecord]:
        """The domain record from its Valkey projection, or None when not provisioned."""
        tid = self._validate_tenant_id(tenant_id)
        pipe = self._r.pipeline()
        pipe.hgetall(self._domain_key(tid))
        pipe.get(self._catalog_version_key(tid))
        data, catalog_version = pipe.execute()
        if not data:
            return None
        return self._record_from_hash(tid, data, catalog_version)

    def _project(self, tid: str) -> None:
        project_tenant(self._r, self.record, tid)
        invalidate_domain_cache(tid)

    def upsert_domain(
        self,
        *,
        tenant_id: str,
        status: str = "provisioning",
        tier: str = "standard",
        desired_workers: int = 1,
        slots_per_worker: int = DEFAULT_SLOTS_PER_WORKER,
        requests_per_minute: int = 0,
        catalog_version: Optional[int] = None,
        media_seats: Optional[int] = None,
        idle_ttl_seconds: Optional[int] = None,
        audit_retention_days: Optional[int] = None,
        seat_log_retention_days: Optional[int] = None,
        user_grant_mode: Optional[str] = None,
        workspace_storage_gib: Optional[int] = None,
        valkey_keep_awake: Optional[bool] = None,
        max_size_class: Optional[str] = None,
        max_package_seats: Optional[int] = None,
        seat_budget_gib: Optional[int] = None,
    ) -> TenantDomainRecord:
        """Create or update a tenant compute domain: the record, then its projection.

        An optional field left ``None`` keeps the stored value (its default on a new domain).
        """
        tid = self._validate_tenant_id(tenant_id)
        if status not in DOMAIN_STATUSES:
            raise TenantDomainValidationError(
                f"Invalid domain status: {status!r}. Must be one of {sorted(DOMAIN_STATUSES)}"
            )
        stored = self.record.get_domain(tid)
        existing = self._record_from_hash(tid, stored) if stored else None
        now = utcnow_iso()
        record = TenantDomainRecord(
            tenant_id=tid,
            status=status,
            tier=tier,
            desired_workers=max(int(desired_workers), 0),
            slots_per_worker=max(int(slots_per_worker), 1),
            requests_per_minute=max(int(requests_per_minute), 0),
            catalog_version=int(catalog_version) if catalog_version is not None else 0,
            media_seats=(
                max(int(media_seats), 1)
                if media_seats is not None
                else (existing.media_seats if existing else 1)
            ),
            idle_ttl_seconds=(
                _normalize_idle_ttl(int(idle_ttl_seconds))
                if idle_ttl_seconds is not None
                else (existing.idle_ttl_seconds if existing else 0)
            ),
            audit_retention_days=(
                max(int(audit_retention_days), 0)
                if audit_retention_days is not None
                else (existing.audit_retention_days if existing else 0)
            ),
            seat_log_retention_days=(
                max(int(seat_log_retention_days), 0)
                if seat_log_retention_days is not None
                else (existing.seat_log_retention_days if existing else 0)
            ),
            user_grant_mode=(
                _normalize_grant_mode(user_grant_mode, strict=True)
                if user_grant_mode is not None
                else (existing.user_grant_mode if existing else "")
            ),
            workspace_storage_gib=(
                max(int(workspace_storage_gib), 0)
                if workspace_storage_gib is not None
                else (existing.workspace_storage_gib if existing else 0)
            ),
            workspace_storage_limit_gib=existing.workspace_storage_limit_gib if existing else 0,
            workspace_retire_max_days=existing.workspace_retire_max_days if existing else 0,
            keep_awake_enabled=existing.keep_awake_enabled if existing else True,
            keep_awake_cap_hours=existing.keep_awake_cap_hours if existing else 0,
            valkey_keep_awake=(
                bool(valkey_keep_awake)
                if valkey_keep_awake is not None
                else (existing.valkey_keep_awake if existing else False)
            ),
            max_size_class=(
                _normalize_max_size_class(max_size_class)
                if max_size_class is not None
                else (existing.max_size_class if existing else "")
            ),
            max_package_seats=(
                max(int(max_package_seats), 0)
                if max_package_seats is not None
                else (existing.max_package_seats if existing else 0)
            ),
            seat_budget_gib=(
                max(int(seat_budget_gib), 0)
                if seat_budget_gib is not None
                else (existing.seat_budget_gib if existing else 0)
            ),
            seat_budget_limit_gib=existing.seat_budget_limit_gib if existing else 0,
            # The schedule caps are the plan editor's and the admin's: a re-provision keeps them.
            schedules_per_person=existing.schedules_per_person if existing else 0,
            schedules_per_organization=existing.schedules_per_organization if existing else 0,
            schedules_per_person_limit=existing.schedules_per_person_limit if existing else None,
            schedules_per_organization_limit=existing.schedules_per_organization_limit if existing else None,
            created_at=existing.created_at if existing and existing.created_at else now,
            updated_at=now,
        )
        fields = {k: "" if v is None else str(v) for k, v in record.to_dict().items() if k != "catalog_version"}
        self.record.put_domain(tid, fields)
        if catalog_version is not None:
            self._r.set(self._catalog_version_key(tid), str(int(catalog_version)))
        self._project(tid)
        logger.info(
            "tenant_domain_upserted",
            tenant_id=tid,
            status=record.status,
            tier=record.tier,
        )
        return self.get_domain(tid) or record

    def set_status(self, tenant_id: str, status: str) -> None:
        """Move a domain between provisioning / ready / suspended."""
        tid = self._validate_tenant_id(tenant_id)
        if status not in DOMAIN_STATUSES:
            raise TenantDomainValidationError(
                f"Invalid domain status: {status!r}. Must be one of {sorted(DOMAIN_STATUSES)}"
            )
        self.record.update_domain(tid, {"status": status, "updated_at": utcnow_iso()})
        self._project(tid)
        logger.info("tenant_domain_status_changed", tenant_id=tid, status=status)

    def set_workspace_storage_limit(self, tenant_id: str, limit_gib: int) -> TenantDomainRecord:
        """The tenant admin's limit on its workspace storage, in GiB (0 = the plan); above the plan is refused."""
        tid = self._validate_tenant_id(tenant_id)
        existing = self.get_domain(tid)
        if existing is None:
            raise TenantDomainValidationError(f"tenant {tid!r} has no compute domain")
        plan = workspace_storage_plan_gib(existing)
        if limit_gib < 0 or limit_gib > plan:
            raise TenantDomainValidationError(
                f"the workspace storage limit is between 1 and the plan's {plan} GiB, or 0 for the plan")
        self.record.update_domain(tid, {"workspace_storage_limit_gib": str(int(limit_gib)), "updated_at": utcnow_iso()})
        self._project(tid)
        logger.info("tenant_workspace_storage_limit_set", tenant_id=tid, limit_gib=limit_gib, plan_gib=plan)
        return self.get_domain(tid) or existing

    def set_seat_budget_limit(self, tenant_id: str, limit_gib: int) -> TenantDomainRecord:
        """The tenant admin's limit on its seat budget, in GiB (0 = the plan).

        Refused above the plan, and below what the tenant's fixed seats hold
        (``seat_budget.fixed_seats_mib``): those always start, so a budget
        under them would refuse every seat started on demand.
        """
        from motet.core.distributed.seats.seat_budget import fixed_seats_mib, seat_budget_plan_gib

        tid = self._validate_tenant_id(tenant_id)
        existing = self.get_domain(tid)
        if existing is None:
            raise TenantDomainValidationError(f"tenant {tid!r} has no compute domain")
        plan = seat_budget_plan_gib(existing)
        if limit_gib < 0 or limit_gib > plan:
            raise TenantDomainValidationError(f"the seat budget limit is between 1 and the plan's {plan} GiB, or 0 for the plan")
        if limit_gib:
            fixed = sum(fixed_seats_mib(tid, domain=existing).values())
            if fixed > limit_gib << 10:
                raise TenantDomainValidationError(
                    f"this organization's seats that always run hold {fixed / 1024:g} GiB; a budget of {limit_gib} GiB "
                    "would refuse every seat started on demand")
        self.record.update_domain(tid, {"seat_budget_limit_gib": str(int(limit_gib)), "updated_at": utcnow_iso()})
        self._project(tid)
        logger.info("tenant_seat_budget_limit_set", tenant_id=tid, limit_gib=limit_gib, plan_gib=plan)
        return self.get_domain(tid) or existing

    def set_schedule_limits(self, tenant_id: str, *, per_person: Optional[int],
                            per_organization: Optional[int]) -> TenantDomainRecord:
        """The tenant admin's limits on how many schedules that can still fire a person and the organization may
        have: None takes a limit off (the plan's cap applies), 0 allows none. Refused above the plan's caps
        (``scheduling.caps.plan_caps``); schedules already over a new limit stay and keep firing."""
        from motet.core.orchestration.scheduling.caps import plan_caps

        tid = self._validate_tenant_id(tenant_id)
        existing = self.get_domain(tid)
        if existing is None:
            raise TenantDomainValidationError(f"tenant {tid!r} has no compute domain")
        person_cap, organization_cap = plan_caps(existing)
        for name, value, cap in (("per_person", per_person, person_cap),
                                 ("per_organization", per_organization, organization_cap)):
            if value is not None and not 0 <= int(value) <= cap:
                raise TenantDomainValidationError(
                    f"the {name.replace('_', ' ')} schedule limit is between 0 and the plan's {cap}, or none")
        self.record.update_domain(tid, {
            "schedules_per_person_limit": "" if per_person is None else str(int(per_person)),
            "schedules_per_organization_limit": "" if per_organization is None else str(int(per_organization)),
            "updated_at": utcnow_iso()})
        self._project(tid)
        logger.info("tenant_schedule_limits_set", tenant_id=tid, per_person=per_person,
                    per_organization=per_organization, plan_person=person_cap, plan_organization=organization_cap)
        return self.get_domain(tid) or existing

    def set_plan(
        self,
        tenant_id: str,
        *,
        tier: Optional[str] = None,
        seat_budget_gib: Optional[int] = None,
        max_size_class: Optional[str] = None,
        max_package_seats: Optional[int] = None,
        schedules_per_person: Optional[int] = None,
        schedules_per_organization: Optional[int] = None,
    ) -> "PlanChange":
        """The operator's change to the tenant's plan; a field left ``None`` keeps its value, nothing else moves.

        ``seat_budget_gib`` 0, ``max_size_class`` "" and ``max_package_seats``
        0 mean the tier's. A change that lowers the seat budget below what
        the tenant's fixed seats hold (``seat_budget.fixed_seats_mib``) is
        refused, as the admin's limit is. An admin's limit left above the
        new plan is cleared (the plan then applies, and a later larger plan
        is not held to it); ``PlanChange.limit_cleared_gib`` says so.
        ``schedules_per_person`` and ``schedules_per_organization`` 0 mean
        the platform's caps; an admin's schedule limit above a new cap is
        cleared the same way (``PlanChange.schedule_limits_cleared``).
        """
        from dataclasses import replace

        from motet.core.distributed.seats.seat_budget import fixed_seats_mib, seat_budget_plan_gib

        tid = self._validate_tenant_id(tenant_id)
        existing = self.get_domain(tid)
        if existing is None:
            raise TenantDomainValidationError(f"tenant {tid!r} has no compute domain")
        changes: Dict[str, Any] = {}
        if tier is not None:
            changes["tier"] = _normalize_tier(tier)
        if seat_budget_gib is not None:
            if int(seat_budget_gib) < 0:
                raise TenantDomainValidationError("the seat budget is a number of GiB, or 0 for the tier's")
            changes["seat_budget_gib"] = int(seat_budget_gib)
        if max_size_class is not None:
            changes["max_size_class"] = _normalize_max_size_class(max_size_class)
        if max_package_seats is not None:
            if int(max_package_seats) < 0:
                raise TenantDomainValidationError("the most seats per package is a number, or 0 for the tier's")
            changes["max_package_seats"] = int(max_package_seats)
        for name, value in (("schedules_per_person", schedules_per_person),
                            ("schedules_per_organization", schedules_per_organization)):
            if value is not None:
                if int(value) < 0:
                    raise TenantDomainValidationError(f"{name} is a number of schedules, or 0 for the platform's")
                changes[name] = int(value)
        if not changes:
            raise TenantDomainValidationError(
                "name at least one of tier, seat_budget_gib, max_size_class, max_package_seats, "
                "schedules_per_person and schedules_per_organization")
        after = replace(existing, **changes)
        before_gib, after_gib = seat_budget_plan_gib(existing), seat_budget_plan_gib(after)
        if after_gib < before_gib:
            fixed = sum(fixed_seats_mib(tid, domain=after).values())
            if fixed > after_gib << 10:
                raise TenantDomainValidationError(
                    f"this organization's seats that always run hold {fixed / 1024:g} GiB; a seat budget of "
                    f"{after_gib} GiB would refuse every seat started on demand")
        cleared = existing.seat_budget_limit_gib if existing.seat_budget_limit_gib > after_gib else 0
        fields = {key: str(value) for key, value in changes.items()}
        if cleared:
            fields["seat_budget_limit_gib"] = "0"
        from motet.core.orchestration.scheduling.caps import plan_caps

        schedule_cleared = {f"{name}_limit": limit for name, cap, limit in zip(
            ("schedules_per_person", "schedules_per_organization"), plan_caps(after),
            (existing.schedules_per_person_limit, existing.schedules_per_organization_limit))
            if limit is not None and limit > cap}
        fields.update({name: "" for name in schedule_cleared})
        fields["updated_at"] = utcnow_iso()
        self.record.update_domain(tid, fields)
        self._project(tid)
        logger.info("tenant_plan_set", tenant_id=tid, changes=changes, seat_budget_before_gib=before_gib,
                    seat_budget_after_gib=after_gib, limit_cleared_gib=cleared,
                    schedule_limits_cleared=schedule_cleared)
        return PlanChange(record=self.get_domain(tid) or after, limit_cleared_gib=cleared,
                          schedule_limits_cleared=schedule_cleared)

    def set_workspace_retire_max(self, tenant_id: str, max_days: int) -> TenantDomainRecord:
        """The tenant admin's maximum days a person's own workspace is kept unused (0 = the platform's)."""
        tid = self._validate_tenant_id(tenant_id)
        existing = self.get_domain(tid)
        if existing is None:
            raise TenantDomainValidationError(f"tenant {tid!r} has no compute domain")
        platform = platform_own_workspace_retire_max_days()
        if max_days < 0 or max_days > platform:
            raise TenantDomainValidationError(
                f"the most days a workspace is kept unused is between 1 and the platform's {platform}, or 0 for it")
        self.record.update_domain(tid, {"workspace_retire_max_days": str(int(max_days)), "updated_at": utcnow_iso()})
        self._project(tid)
        logger.info("tenant_workspace_retire_max_set", tenant_id=tid, max_days=max_days, platform_days=platform)
        return self.get_domain(tid) or existing

    def set_audit_retention(self, tenant_id: str, days: int) -> TenantDomainRecord:
        """The organization's days its audit rows are kept: 30 to the operator's maximum, or 0 for the platform's."""
        tid = self._validate_tenant_id(tenant_id)
        existing = self.get_domain(tid)
        if existing is None:
            raise TenantDomainValidationError(f"tenant {tid!r} has no compute domain")
        ceiling = max_audit_retention_days()
        if days != 0 and not MIN_AUDIT_RETENTION_DAYS <= days <= ceiling:
            raise TenantDomainValidationError(
                f"audit rows are kept between {MIN_AUDIT_RETENTION_DAYS} and {ceiling} days, or 0 for the "
                "platform's")
        self.record.update_domain(tid, {"audit_retention_days": str(int(days)), "updated_at": utcnow_iso()})
        self._project(tid)
        logger.info("tenant_audit_retention_set", tenant_id=tid, days=days, ceiling=ceiling)
        return self.get_domain(tid) or existing

    def set_keep_awake(self, tenant_id: str, *, enabled: bool, cap_hours: int) -> TenantDomainRecord:
        """The tenant admin's keep-awake setting: whether people may keep a workspace running, and for at most how
        many hours (0 = the default, 8; at most the platform's 24)."""
        tid = self._validate_tenant_id(tenant_id)
        existing = self.get_domain(tid)
        if existing is None:
            raise TenantDomainValidationError(f"tenant {tid!r} has no compute domain")
        if cap_hours < 0 or cap_hours > KEEP_AWAKE_CEILING_HOURS:
            raise TenantDomainValidationError(
                f"a workspace is kept running for between 1 and {KEEP_AWAKE_CEILING_HOURS} hours, or 0 for the default "
                f"({DEFAULT_KEEP_AWAKE_CAP_HOURS})")
        self.record.update_domain(tid, {"keep_awake_enabled": "true" if enabled else "false",
                                        "keep_awake_cap_hours": str(int(cap_hours)), "updated_at": utcnow_iso()})
        self._project(tid)
        logger.info("tenant_keep_awake_set", tenant_id=tid, enabled=enabled, cap_hours=cap_hours)
        return self.get_domain(tid) or existing

    def set_catalog_version(self, tenant_id: str, catalog_version: int) -> None:
        """Record the platform-catalog version materialized into ``{tenant}:fd:`` (Valkey only: derived)."""
        tid = self._validate_tenant_id(tenant_id)
        self._r.set(self._catalog_version_key(tid), str(int(catalog_version)))
        invalidate_domain_cache(tid)

    def delete_domain(self, tenant_id: str) -> None:
        """Remove a domain record (tenant catalog entry itself is untouched)."""
        tid = self._validate_tenant_id(tenant_id)
        self.record.delete_domain(tid)
        self._r.delete(self._catalog_version_key(tid))
        self._project(tid)
        logger.info("tenant_domain_deleted", tenant_id=tid)

    def stored_domains(self, tenant_ids: List[str]) -> Dict[str, TenantDomainRecord]:
        """The domains of ``tenant_ids`` as the record stores them (catalog_version left at 0), by tenant id.

        Reads the record, not the projection, so no tenant's Valkey is read
        or woken: an operator's listing of plans shows a sleeping tenant too.
        A tenant with no domain, or whose id is not a domain id, is left out.
        """
        out: Dict[str, TenantDomainRecord] = {}
        for tenant_id in tenant_ids:
            try:
                tid = self._validate_tenant_id(tenant_id)
            except TenantDomainValidationError:
                continue
            stored = self.record.get_domain(tid)
            record = self._record_from_hash(tid, stored) if stored else None
            if record is not None:
                out[tid] = record
        return out

    def list_domains(self) -> List[TenantDomainRecord]:
        """All tenants in the projected index that have a projected domain.

        A tenant whose Valkey sleeps is left out unless this is its work
        (``tenant_valkey_sleep.waking``): its domain record is in that
        Valkey, and a listing across tenants never wakes one. So is one
        whose Valkey does not answer (``skipped_tenant``): the listing names
        the tenants it could read, not every tenant there is
        (``stored_domains`` answers for the others).
        """
        from motet.core.distributed.tenant_valkey_sleep import asleep_not_woken, skipped_tenant, wakes_for

        asleep = asleep_not_woken()
        results: List[TenantDomainRecord] = []
        for tid in sorted(smembers_ids(self._r, TENANT_INDEX_KEY)):
            if tid in asleep:
                continue
            try:
                record = self.get_domain(tid)
            except TenantDomainValidationError:
                continue
            except Exception as exc:
                if not wakes_for(tid) and skipped_tenant(exc, what="tenant_domains", tenant_id=tid):
                    continue
                raise
            if record is not None:
                results.append(record)
        return results


def ensure_tenant_catalog(tenant_id: str, *, name: Optional[str] = None) -> bool:
    """Create the tenant's catalog record and its ``default`` project when absent; True when the record was created.

    A tenant with a domain record and no catalog record is missing from the
    tenant listings and gets no encryption key at provisioning (creating the
    catalog record mints it). A new record takes ``name``, else a seeded
    tenant's display name (``Acme`` for ``acme``), else the id. An existing
    record, its name included, is left as it is.
    """
    from motet.core.tenancy.tenant_registry import TenantConflictError, TenantRegistry

    from motet.core.tenancy.catalog_seed import seed_name

    tid = normalize_domain_tenant_id(tenant_id)
    catalog = TenantRegistry()
    try:
        catalog.create_tenant(tenant_id=tid, name=(name or seed_name(tid) or tid).strip() or tid)
        return True
    except TenantConflictError:
        catalog.ensure_default_project(tid)
        return False


def seed_product_domain(
    tenant_id: str,
    *,
    desired_workers: int = 2,
    name: Optional[str] = None,
) -> TenantDomainRecord:
    """
    Idempotently create the tenant catalog row and a ready compute domain.

    Used by local compose (``MOTET_SEED_TENANT_DOMAINS``, at the platform worker's boot) so Chat Explorer's
    Keycloak ``acme`` org has a fail-closed seat without a manual provision.
    Does not COPY the discovery catalog or create search indexes: the
    platform worker's boot materializes ``{tenant}:fd:`` for a tenant
    without a manifest and ensures its artifact index; assigned workers
    adopt.
    """
    from motet.core.distributed.tenant_valkeys import provision_missing

    tid = normalize_domain_tenant_id(tenant_id)
    # Its catalog record, default project and domain are projected into its own Valkey: on a new stack, map it first.
    failed = provision_missing([tid])["errors"]
    if failed:
        raise RuntimeError(f"tenant {tid!r}'s Valkey did not start: {failed[tid]}")
    ensure_tenant_catalog(tid, name=name)
    record = TenantDomainRegistry().upsert_domain(
        tenant_id=tid,
        status="ready",
        desired_workers=max(int(desired_workers), 1),
    )
    logger.info(
        "tenant_product_domain_seeded",
        tenant_id=tid,
        desired_workers=record.desired_workers,
    )
    return record


ENV_SEED_TENANT_DOMAINS = "MOTET_SEED_TENANT_DOMAINS"


def ensure_shared_kek_tenants_logged() -> None:
    """Mint the KEK of each shared identity (``SHARED_KEK_TENANTS``: MCP discovery) when it has none, at boot.

    A seat reads that KEK through the vault's ``/resolve`` and cannot mint
    it; a new stack has none until the platform makes it. A failure is
    logged, never raised.
    """
    from motet.core.distributed.tenant_keys import SHARED_KEK_TENANTS
    from motet.core.security.encryption_service import get_encryption_service

    for tid in sorted(SHARED_KEK_TENANTS):
        try:
            get_encryption_service().get_tenant_key(tid)  # mints and stores it when absent
        except Exception as e:
            logger.error("shared_kek_ensure_failed", tenant_id=tid, error=str(e), error_type=type(e).__name__,
                         exc_info=True)


def seed_product_domains_logged() -> None:
    """Seed each tenant ``MOTET_SEED_TENANT_DOMAINS`` names (local Compose: ``acme``) at the platform worker's boot.

    The platform worker can start a tenant's Valkey, which the domain is
    written to; a failure is logged per tenant, never raised. A tenant whose
    Valkey sleeps is left as it is: it was seeded before it slept, and a
    boot does not wake it.
    """
    import os

    from motet.core.distributed.tenant_valkey_sleep import sleep_enabled, valkey_asleep

    for token in (os.getenv(ENV_SEED_TENANT_DOMAINS) or "").replace(";", ",").split(","):
        tid = token.strip().lower()
        if not tid:
            continue
        if sleep_enabled() and valkey_asleep(tid):
            logger.info("tenant_product_domain_seed_skipped_asleep", tenant_id=tid)
            continue
        try:
            seed_product_domain(tid)
        except Exception as e:
            logger.error("tenant_product_domain_seed_failed", tenant_id=tid, error=str(e),
                         error_type=type(e).__name__, exc_info=True)


# ---------------------------------------------------------------------------
# Cached read path (router / rate-limit hot path)
# ---------------------------------------------------------------------------

_CACHE_TTL_SECONDS = env_float("MOTET_TENANT_DOMAIN_CACHE_SECONDS", 15.0)
# tenant_id -> (expires_at_monotonic, record_or_None)
_domain_cache: Dict[str, tuple] = {}


def invalidate_domain_cache(tenant_id: Optional[str] = None) -> None:
    """Drop cached domain lookups (one tenant, or the whole cache)."""
    if tenant_id is None:
        _domain_cache.clear()
    else:
        _domain_cache.pop(normalize_tenant_id(tenant_id), None)


def _lookup_domain(tenant_id: Optional[str]) -> tuple:
    """``(record or None, lookup_failed)``: cached answers, and whether this one could not be had.

    A failed lookup (Redis unreachable, a record that does not validate) is
    logged and never cached, so the next call asks again. A tenant whose
    Valkey answers ``ASLEEP`` (asleep or going to sleep, read by no work of
    that tenant) is answered from its stored record (``stored_domains``).
    """
    tid = normalize_tenant_id(tenant_id)
    if not tid or not is_usable_tenant_id(tid) or tid in _RESERVED_DOMAIN_IDS:
        return None, False
    now = time.monotonic()
    cached = _domain_cache.get(tid)
    if cached is not None and cached[0] > now:
        return cached[1], False
    try:
        record = TenantDomainRegistry().get_domain(tid)
    except Exception as e:
        from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

        if not is_asleep_error(e):
            logger.error("tenant_domain_lookup_failed", tenant_id=tid, error=str(e), error_type=type(e).__name__)
            return None, True
        # Its Valkey sleeps, or is going to sleep, and this is no work of that tenant (a page over tenants): the
        # domain as its record stores it, which wakes nothing.
        try:
            record = TenantDomainRegistry().stored_domains([tid]).get(tid)
        except Exception as stored_error:
            logger.error("tenant_domain_lookup_failed", tenant_id=tid, error=str(stored_error),
                         error_type=type(stored_error).__name__, asleep=True)
            return None, True
        logger.info("tenant_domain_read_from_record", tenant_id=tid, reason=str(e))
    _domain_cache[tid] = (now + _CACHE_TTL_SECONDS, record)
    return record, False


def get_tenant_domain(tenant_id: Optional[str]) -> Optional[TenantDomainRecord]:
    """
    Cached domain lookup. Returns None for tenants without a provisioned
    domain, for unusable tenant ids, and when the lookup fails (logged, not
    cached). ``tenant_domain_is_enforced`` does not read a failed lookup as
    "no domain".
    """
    record: Optional[TenantDomainRecord] = _lookup_domain(tenant_id)[0]
    return record


class TenantDomainLookupFailed(RuntimeError):
    """A tenant's domain record could not be read (Valkey unreachable, a record that does not validate)."""


def get_tenant_domain_or_raise(tenant_id: Optional[str]) -> Optional[TenantDomainRecord]:
    """
    Cached domain lookup that never reads a failed lookup as "no domain".
    None means the tenant has no provisioned domain (or the id is not a
    usable tenant id); a lookup that fails raises ``TenantDomainLookupFailed``.
    """
    looked_up, failed = _lookup_domain(tenant_id)
    if failed:
        raise TenantDomainLookupFailed(f"the domain record of tenant {tenant_id!r} could not be read")
    record: Optional[TenantDomainRecord] = looked_up
    return record


def tenant_domain_is_enforced(tenant_id: Optional[str]) -> bool:
    """
    True when this tenant has a compute domain, so a command that finds none
    of its seats is demand for a wake. Any domain record counts, including
    ``suspended`` (the wake then refuses, by design). A lookup that fails
    (Redis unreachable, a record that does not validate) counts too: the
    wake, not the lookup, decides.
    """
    record, failed = _lookup_domain(tenant_id)
    return record is not None or failed
