"""
Motet - Provider Policy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    Who may use the platform's model provider keys, and on what terms: a
    policy per tenant and per provider with a platform default, so a free
    trial, included credit, resale or own-keys-only is a setting.

    - **Record.** ``catalog.provider_policies``: the row for ``platform`` is
      the default; a tenant's row overrides it field by field (per provider
      ``platform_fallback``, ``default``, ``allowance``, ``markup_pct``)
      and holds the tenant's own tightening (``own_keys_only``). A write
      moves the ``provider_policy`` revision.
    - **Effective policy** (``effective``): per provider, the platform's
      key may be used when the platform layer (the tenant's override, else
      the default; true when neither says) allows it and the provider is
      not in the tenant's ``own_keys_only``. The allowance and markup are
      the tenant's override's, else the default's.
    - **Projection.** Each tenant's effective policy is projected to
      ``{tenant}:budget:config:{tenant}:providers`` (read-only for seats)
      at revision tenant revision + default revision, so a change to either
      moves it; ``reconcile_policy_projection`` (``imf.catalog.project``)
      rebuilds what Valkey lost, for every catalog tenant.
    - **Allowance counters.** Spend paid by the platform's keys, per tenant
      and period (``once``: all time; ``month``: the calendar month, UTC),
      beside the budget counters; the caller adds each platform-key call's
      cost after it, and the budget counter rebuild restores them from the
      spend record.

Dependencies:
    - motet.core.records: the catalog pool, revisions, ``project``, ``reconcile_projection``
    - motet.core.distributed.redis_manager: the portal-aware Valkey client
    - pydantic: the policy document

Usage:
    from motet.core.models.provider_policy import effective_policy, platform_fallback_allowed

    if platform_fallback_allowed("acme", "openai"):
        ...
    policy = effective_policy("acme")   # fallback per provider, allowance, markup

Notes:
    - A process reads the projection; when it is missing (Valkey lost it),
      a process holding the catalog login reads the record, any other the
      shipping default (every provider allowed, no allowance, no markup).
      The vault's ``/resolve`` checks the record before it hands a seat a
      platform key, so a lost projection never opens an own-keys-only
      tenant to the platform's keys.
    - Only "no catalog login" (``CatalogUnavailable``) gives the shipping
      default. Any other record read error raises
      ``ProviderPolicyUnavailable`` (logged at error): an outage is never
      read as "no policy", which would drop a tenant's own-keys-only and
      provider denials.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

import structlog
from pydantic import BaseModel, ConfigDict, Field

from motet.core.distributed.tenant_keys import product_key, tenant_key, normalize_tenant_id
from motet.core.records.slot import RecordSlot

logger = structlog.get_logger(__name__)

FAMILY = "provider_policy"
DEFAULT_OWNER = "platform"
SENTINEL_KEY = product_key("catalog:projected:provider_policy")
ALLOWANCE_TTL_SECONDS = 86400 * 400

PROVIDERS: Tuple[str, ...] = ("openai", "anthropic", "gemini", "xai", "moonshot", "deepseek", "meta")


class Allowance(BaseModel):
    """Spend the platform's keys may carry for a tenant before ``on_exhausted`` applies."""

    model_config = ConfigDict(extra="forbid")

    usd: float = Field(..., ge=0, description="USD of platform-key spend covered per period", json_schema_extra={"example": 25.0})
    period: Literal["once", "month"] = Field("month", description="once (all time) or month (each calendar month, UTC)",
                                             json_schema_extra={"example": "month"})
    on_exhausted: Literal["refuse", "warn", "bill_overage"] = Field(
        "refuse", description="Past the allowance: refuse the call, let it through unbilled with a warning event, "
                              "or let it through billed", json_schema_extra={"example": "refuse"})


class ProviderTerms(BaseModel):
    """The platform layer's terms for one provider (or every provider not listed)."""

    model_config = ConfigDict(extra="forbid")

    platform_fallback: Optional[bool] = Field(
        None, description="Whether the platform's key may be used when the tenant has none; null inherits",
        json_schema_extra={"example": False})


class PolicyDocument(BaseModel):
    """A policy row: the platform default, or a tenant's override (absent fields inherit the default)."""

    model_config = ConfigDict(extra="forbid")

    default: ProviderTerms = Field(default_factory=ProviderTerms, description="Terms for every provider not listed")
    providers: Dict[str, ProviderTerms] = Field(default_factory=dict, description="Terms per provider id",
                                                json_schema_extra={"example": {"openai": {"platform_fallback": False}}})
    allowance: Optional[Allowance] = Field(None, description="The allowance on platform-key spend; null inherits "
                                                             "(on the default: no allowance)")
    markup_pct: Optional[float] = Field(None, ge=0, description="Percent over cost platform-key spend is billed at; "
                                                                "null inherits (on the default: 0)",
                                        json_schema_extra={"example": 10.0})
    own_keys_only: List[str] = Field(default_factory=list,
                                     description="Providers the tenant itself chose to use only its own key for "
                                                 "(a tenant's row only)", json_schema_extra={"example": ["anthropic"]})
    own_endpoints: Optional[bool] = Field(
        default=None, description="Whether the tenant may use model endpoints of its own; null inherits (on the default: yes)",
        json_schema_extra={"example": False})

    def platform_layer(self) -> "PolicyDocument":
        """This document without the tenant's own tightening."""
        return self.model_copy(update={"own_keys_only": []})

    def is_empty(self) -> bool:
        return self == PolicyDocument()


class EffectivePolicy(BaseModel):
    """What applies to one tenant's calls now."""

    fallback: Dict[str, bool] = Field(default_factory=dict, description="Per provider: may the platform's key be used")
    platform_fallback: Dict[str, bool] = Field(default_factory=dict,
                                               description="Per provider: what the platform's terms allow, before the "
                                                           "tenant's own tightening")
    allowance: Optional[Allowance] = Field(None, description="The allowance on platform-key spend, if any")
    markup_pct: float = Field(0.0, description="Percent over cost platform-key spend is billed at")
    own_keys_only: List[str] = Field(default_factory=list, description="The tenant's own tightening")
    default_fallback: bool = Field(True, description="What applies to a name not listed, such as a model endpoint "
                                                     "of the operator's")
    own_endpoints: bool = Field(default=True, description="Whether the tenant may use model endpoints of its own")

    def allows(self, provider: str) -> bool:
        return self.fallback.get((provider or "").strip().lower(), self.default_fallback)


SHIPPING_DEFAULT = PolicyDocument(default=ProviderTerms(platform_fallback=True))


def effective(default_doc: Optional[PolicyDocument], tenant_doc: Optional[PolicyDocument],
              providers: Tuple[str, ...] = PROVIDERS) -> EffectivePolicy:
    """A tenant's effective policy from the platform default and its own row."""
    base = default_doc or SHIPPING_DEFAULT
    own = tenant_doc or PolicyDocument()

    def _layer(provider: str) -> bool:
        for doc in (own, base):
            terms = doc.providers.get(provider)
            if terms is not None and terms.platform_fallback is not None:
                return terms.platform_fallback
            if doc.default.platform_fallback is not None:
                return doc.default.platform_fallback
        return True

    tightened = {p.strip().lower() for p in own.own_keys_only}
    named = set(providers) | set(base.providers) | set(own.providers) | tightened
    platform = {p: _layer(p) for p in sorted(named)}
    own_endpoints = own.own_endpoints if own.own_endpoints is not None else base.own_endpoints
    return EffectivePolicy(
        default_fallback=_layer(""),
        own_endpoints=own_endpoints is not False,
        fallback={p: allowed and p not in tightened for p, allowed in platform.items()},
        platform_fallback=platform,
        allowance=own.allowance if own.allowance is not None else base.allowance,
        markup_pct=float(own.markup_pct if own.markup_pct is not None else (base.markup_pct or 0.0)),
        own_keys_only=sorted(tightened),
    )


# ---------------------------------------------------------------------------
# Record
# ---------------------------------------------------------------------------


class ProviderPolicyRecord:
    """What the providers API and the projection need from the record."""

    def get(self, owner: str) -> Optional[PolicyDocument]: raise NotImplementedError
    def put(self, owner: str, doc: PolicyDocument, *, actor: str) -> None: raise NotImplementedError
    def delete(self, owner: str) -> bool: raise NotImplementedError
    def revision(self, owner: str) -> int: raise NotImplementedError
    def revisions(self) -> List[Tuple[str, int]]: raise NotImplementedError


class PostgresProviderPolicyRecord(ProviderPolicyRecord):
    """``catalog.provider_policies`` through the catalog login."""

    def __init__(self, pool: Any = None) -> None:
        self._pool = pool

    @property
    def pool(self) -> Any:
        from motet.core.records.catalog import catalog_pool

        return self._pool or catalog_pool()

    def get(self, owner: str) -> Optional[PolicyDocument]:
        def _fn(cur: Any) -> Optional[PolicyDocument]:
            cur.execute("SELECT policy FROM catalog.provider_policies WHERE tenant_id = %s", (owner,))
            found = cur.fetchone()
            if not found:
                return None
            raw = found[0] if isinstance(found[0], dict) else json.loads(found[0])
            return PolicyDocument.model_validate(raw)

        return self.pool.run("provider_policy_get", _fn)

    def put(self, owner: str, doc: PolicyDocument, *, actor: str) -> None:
        from motet.core.records.catalog import bump_revision
        from motet.core.records.postgres import jsonb

        def _fn(cur: Any) -> None:
            with cur.connection.transaction():
                cur.execute(
                    "INSERT INTO catalog.provider_policies (tenant_id, policy, updated_by) VALUES (%s, %s, %s) "
                    "ON CONFLICT (tenant_id) DO UPDATE SET policy = EXCLUDED.policy, "
                    "updated_by = EXCLUDED.updated_by, updated_at = now()",
                    (owner, jsonb(doc.model_dump(mode="json", exclude_none=True)), actor or ""))
                bump_revision(cur, FAMILY, owner)

        self.pool.run("provider_policy_put", _fn)

    def delete(self, owner: str) -> bool:
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> bool:
            with cur.connection.transaction():
                cur.execute("DELETE FROM catalog.provider_policies WHERE tenant_id = %s", (owner,))
                deleted = cur.rowcount > 0
                bump_revision(cur, FAMILY, owner)
                return deleted

        return bool(self.pool.run("provider_policy_delete", _fn))

    def revision(self, owner: str) -> int:
        def _fn(cur: Any) -> int:
            cur.execute("SELECT rev FROM catalog.revisions WHERE family = %s AND owner = %s", (FAMILY, owner))
            found = cur.fetchone()
            return int(found[0]) if found else 0

        return self.pool.run("provider_policy_revision", _fn)

    def revisions(self) -> List[Tuple[str, int]]:
        from motet.core.records.catalog import family_revisions

        return family_revisions(self.pool, FAMILY)


record_slot: RecordSlot[ProviderPolicyRecord] = RecordSlot(PostgresProviderPolicyRecord)
get_provider_policy_record = record_slot.get


def record_effective(record: ProviderPolicyRecord, tenant_id: Optional[str]) -> EffectivePolicy:
    """A tenant's effective policy read from the record (the platform default for no tenant)."""
    default_doc = record.get(DEFAULT_OWNER)
    if not tenant_id or tenant_id == DEFAULT_OWNER:
        return effective(default_doc, None)
    return effective(default_doc, record.get(tenant_id))


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


def policy_key(tenant_id: str) -> str:
    """Under ``{tenant}:budget:config:``, read-only for seats."""
    return tenant_key(tenant_id, f"budget:config:{tenant_id}:providers")


def revision_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, f"budget:config:{tenant_id}:providers:rev")


def projected_revision(record: ProviderPolicyRecord, tenant_id: str) -> int:
    """The tenant's projection revision: its own revision plus the default's, so a change to either moves it."""
    return record.revision(tenant_id) + record.revision(DEFAULT_OWNER)


def project_policy(redis: Any, record: ProviderPolicyRecord, tenant_id: str) -> bool:
    """Project a tenant's effective policy at its revision; True when Valkey took it. Never raises."""
    from motet.core.records.cache import ProjectionOp, project

    try:
        revision = projected_revision(record, tenant_id)
        if revision <= 0:
            return False
        policy = record_effective(record, tenant_id)
        return project(redis, revision_key(tenant_id), revision,
                       [ProjectionOp.hash(policy_key(tenant_id), {"policy": policy.model_dump_json()})])
    except Exception as exc:
        logger.error("provider_policy_projection_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return False


def _catalog_tenants() -> List[str]:
    from motet.core.tenancy.tenant_registry import TenantRegistry

    return sorted(t.id for t in TenantRegistry().list_tenants())


def reconcile_policy_projection(
    redis: Any, record: ProviderPolicyRecord, *, force: bool = False,
    tenants: Optional[Callable[[], List[str]]] = None,
) -> Dict[str, Any]:
    """Project every catalog tenant's effective policy that Valkey lost or holds behind the record."""
    from motet.core.records.cache import reconcile_projection

    list_tenants = tenants or _catalog_tenants

    def _revisions() -> List[Tuple[str, int]]:
        base = record.revision(DEFAULT_OWNER)
        if base <= 0 and not dict(record.revisions()):
            return []  # no policy was ever written: everyone runs the shipping default
        return [(t, record.revision(t) + base) for t in list_tenants() if t != DEFAULT_OWNER]

    return reconcile_projection(
        redis, label=FAMILY, sentinel_key=SENTINEL_KEY, revisions=_revisions, revision_key=revision_key,
        rebuild=lambda tenant_id: project_policy(redis, record, tenant_id), force=force,
    )


def project_after_write(redis: Any, record: ProviderPolicyRecord, owner: str) -> Dict[str, Any]:
    """Project what a write changed: one tenant, or every catalog tenant for the default."""
    if owner != DEFAULT_OWNER:
        return {"projected": [owner] if project_policy(redis, record, owner) else []}
    return reconcile_policy_projection(redis, record, force=True)


# ---------------------------------------------------------------------------
# Writes: the record, the projection, an audit row
# ---------------------------------------------------------------------------

AUDIT_POLICY_SET = "api.provider_policy_set"
AUDIT_POLICY_CLEARED = "api.provider_policy_cleared"


def _audit(command_type: str, owner: str, actor: str) -> None:
    """One audit row for a policy change: who, when, whose policy (the record holds the terms)."""
    try:
        import uuid

        from motet.core.audit.events import record_api_action

        record_api_action({
            "command_id": str(uuid.uuid4()), "command_type": command_type,
            "task_id": f"provider_policy:{owner}",
            "tenant_id": owner, "principal_id": actor,
            "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        })
    except Exception as exc:
        logger.warning("provider_policy_audit_failed", owner=owner, error=str(exc), error_type=type(exc).__name__)


def write_policy(owner: str, doc: PolicyDocument, *, actor: str, redis: Any = None,
                 record: Optional[ProviderPolicyRecord] = None, audit: str = AUDIT_POLICY_SET) -> EffectivePolicy:
    """Store ``owner``'s policy (``platform`` for the default), project what it changed; the owner's effective policy."""
    rec = record or get_provider_policy_record()
    if doc.is_empty() and owner != DEFAULT_OWNER:
        rec.delete(owner)
    else:
        rec.put(owner, doc, actor=actor)
    logger.info("provider_policy_written", owner=owner, actor=actor)
    _audit(audit, owner, actor)
    try:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        project_after_write(redis or get_sync_redis_client("provider_policy"), rec, owner)
    except Exception as exc:
        # The platform's reconcile projects it within its pass.
        logger.error("provider_policy_project_failed", owner=owner, error=str(exc), exc_info=True)
    return record_effective(rec, None if owner == DEFAULT_OWNER else owner)


def clear_policy(owner: str, *, actor: str, keep_own_keys_only: bool = True, redis: Any = None,
                 record: Optional[ProviderPolicyRecord] = None) -> EffectivePolicy:
    """Drop ``owner``'s platform terms so it inherits the default again (its own tightening kept)."""
    rec = record or get_provider_policy_record()
    current = rec.get(owner)
    kept = PolicyDocument(own_keys_only=current.own_keys_only) if (current and keep_own_keys_only) else PolicyDocument()
    return write_policy(owner, kept, actor=actor, redis=redis, record=rec, audit=AUDIT_POLICY_CLEARED)


# ---------------------------------------------------------------------------
# Reading the effective policy at call time
# ---------------------------------------------------------------------------


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client, get_sync_redis_client

    return get_portal_redis_client("provider_policy", sync_client=get_sync_redis_client("provider_policy"))


class ProviderPolicyUnavailable(RuntimeError):
    """A tenant's provider policy could not be read; the platform's keys are not used for it."""


def effective_policy(tenant_id: Optional[str]) -> EffectivePolicy:
    """The effective policy for ``tenant_id``'s calls: the projection, else the record, else the shipping default."""
    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        return effective(None, None)
    try:
        from motet.core.utils.redis_decode import redis_text

        raw = _redis().hget(policy_key(tenant), "policy")
        if raw is not None:
            return EffectivePolicy.model_validate_json(redis_text(raw))
    except Exception as exc:
        logger.warning("provider_policy_projection_unreadable", tenant_id=tenant, error=str(exc),
                       error_type=type(exc).__name__)
    from motet.core.records.catalog import CatalogUnavailable

    try:
        return record_effective(get_provider_policy_record(), tenant)
    except CatalogUnavailable as exc:
        # A seat or a Compose worker holds no catalog login: the shipping
        # default (the vault's /resolve checks the record before a seat gets
        # a platform key).
        logger.debug("provider_policy_record_unavailable", tenant_id=tenant, error_type=type(exc).__name__)
        return effective(None, None)
    except Exception as exc:
        logger.error("provider_policy_record_unreadable", tenant_id=tenant, error=str(exc),
                     error_type=type(exc).__name__, note="refusing rather than using the shipping default",
                     exc_info=True)
        raise ProviderPolicyUnavailable(f"provider policy for tenant {tenant!r} could not be read") from exc


def platform_fallback_allowed(tenant_id: Optional[str], provider: str) -> bool:
    """True when ``tenant_id`` may use the platform's key for ``provider``."""
    return effective_policy(tenant_id).allows(provider)


# ---------------------------------------------------------------------------
# Allowance counters
# ---------------------------------------------------------------------------


def allowance_period_key(period: str, now: Optional[datetime] = None) -> str:
    moment = now or datetime.now(timezone.utc)
    return "once" if period == "once" else moment.strftime("%Y-%m")


def allowance_key(tenant_id: str, period: str, now: Optional[datetime] = None) -> str:
    """Platform-key spend for the period: beside the budget counters, which seats increment."""
    return tenant_key(tenant_id, f"budget:usage:platform_keys:{tenant_id}:{allowance_period_key(period, now)}")


def allowance_used(tenant_id: str, allowance: Optional[Allowance], *, redis: Any = None) -> float:
    """USD of platform-key spend counted against ``allowance`` this period (0 without one)."""
    if allowance is None or not tenant_id:
        return 0.0
    from motet.core.utils.redis_decode import redis_text

    try:
        raw = (redis or _redis()).hget(allowance_key(tenant_id, allowance.period), "cost_usd")
        return float(redis_text(raw)) if raw is not None else 0.0
    except Exception as exc:
        logger.warning("provider_allowance_unreadable", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        return 0.0


def add_platform_spend(tenant_id: str, allowance: Optional[Allowance], cost_usd: float, *,
                       redis: Any = None) -> Tuple[float, float]:
    """Add one platform-key call's cost to the period's counter; (before, after). (0, 0) without an allowance."""
    if allowance is None or not tenant_id or cost_usd <= 0:
        used = allowance_used(tenant_id, allowance, redis=redis)
        return used, used
    client = redis or _redis()
    key = allowance_key(tenant_id, allowance.period)
    after = float(client.hincrbyfloat(key, "cost_usd", float(cost_usd)))
    if allowance.period != "once":
        client.expire(key, ALLOWANCE_TTL_SECONDS)
    return after - float(cost_usd), after


def allowance_exhausted(tenant_id: Optional[str], policy: Optional[EffectivePolicy] = None) -> bool:
    """True when ``tenant_id`` has an allowance and this period's platform-key spend has reached it."""
    if not tenant_id:
        return False
    current = policy or effective_policy(tenant_id)
    if current.allowance is None:
        return False
    return allowance_used(tenant_id, current.allowance) >= current.allowance.usd


__all__ = [
    "ALLOWANCE_TTL_SECONDS", "AUDIT_POLICY_CLEARED", "AUDIT_POLICY_SET", "Allowance", "clear_policy",
    "write_policy", "DEFAULT_OWNER", "EffectivePolicy", "FAMILY", "PolicyDocument", "PostgresProviderPolicyRecord",
    "ProviderPolicyRecord", "ProviderTerms", "SHIPPING_DEFAULT", "add_platform_spend", "allowance_exhausted",
    "ProviderPolicyUnavailable", "allowance_key", "allowance_used", "effective", "effective_policy",
    "get_provider_policy_record",
    "platform_fallback_allowed", "policy_key", "project_after_write", "project_policy", "record_effective",
    "reconcile_policy_projection", "record_slot", "revision_key",
]
