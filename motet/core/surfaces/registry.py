"""
Motet - Surfaces Catalog Registry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    A tenant's catalog of conversation surfaces and its agents' surface
    allow-list overrides. A surface is the channel a conversation happens
    on; a chat or conversation request names one, and it must be in the
    caller's tenant's catalog:

    - **Built-in** (``demo_chat``, ``openai_compat``, ``ops_dashboard``,
      ``cli``): in every tenant's catalog, read-only.
    - **Tenant** (a bare id, ``partner_portal``): created, edited and
      deleted by the tenant's admin.
    - **Bundle** (``<bundle>.<id>``, ``cursor.cursor_ide``): declared in an
      installed bundle's ``config/surfaces.yaml`` and set by the platform
      for each tenant that installs it (``set_bundle_surfaces``); read-only
      here.

    An agent's override (set by the tenant's admin) replaces the agent's
    configured ``allowed_surface_ids`` in that tenant. An empty or missing
    allow-list means every surface in the catalog. Surface ids are
    lowercase snake_case or kebab-case; a bundle's are qualified by its id.

Dependencies:
    - motet.core.surfaces.record: the Postgres record and its projection
    - motet.core.audit.events: one Audit row per change
    - motet.core.distributed.redis_manager: the portal-aware Valkey client

Usage:
    from motet.core.surfaces import SurfaceRegistry

    registry = SurfaceRegistry("acme")
    registry.create(surface_id="partner_portal", display_name="Partner Portal", created_by="admin@acme")
    registry.set_agent_allowlist("core.default", ["demo_chat", "cli"], actor="admin@acme")

Notes:
    - Reads take the tenant's projection (``{tenant}:surfaces:*``); with
      none (Valkey lost it, or the tenant never wrote one) a process
      holding the catalog login reads the record, any other (a seat) sees
      the built-ins and no overrides. A failed Valkey read raises.
    - Writes need the catalog login (the API, the platform worker): an
      Audit row first (nothing is stored when it cannot be written), then
      the record, then the projection.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.surfaces.record import (
    SOURCE_TENANT,
    Override,
    SurfaceCatalogRecord,
    SurfaceRow,
    allow_key,
    bundle_source,
    catalog_key,
    decode_override,
    get_surface_record,
    project_surfaces,
    revision_key,
)

logger = structlog.get_logger(__name__)

REDIS_CLIENT_ID = "surface_registry"
SOURCE_BUILTIN = "builtin"

# The channels Motet's own clients use; in every tenant's catalog.
BUILTIN_SURFACES: Dict[str, Dict[str, str]] = {
    "demo_chat": {
        "display_name": "Demo Chat",
        "description": "Chat Explorer / demo chat default surface",
    },
    "openai_compat": {
        "display_name": "OpenAI Compatible",
        "description": "OpenAI-compatible API facade (/v1) conversations",
    },
    "ops_dashboard": {
        "display_name": "Ops Dashboard",
        "description": "Manage / ops dashboard admin chat",
    },
    "cli": {
        "display_name": "CLI",
        "description": "Motet CLI chat surface",
    },
}

# A bare id (built-in, tenant, or a bundle's own before it is qualified),
# and a bundle's qualified by the bundle's id.
ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,62}$")
QUALIFIED_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}\.[a-z][a-z0-9_-]{1,62}$")

AUDIT_SURFACE_CREATE = "api.surface_create"
AUDIT_SURFACE_UPDATE = "api.surface_update"
AUDIT_SURFACE_DELETE = "api.surface_delete"
AUDIT_OVERRIDE_SET = "api.surface_override_set"
AUDIT_OVERRIDE_CLEAR = "api.surface_override_clear"


class SurfaceRegistryError(Exception):
    """Base error for surface catalog operations."""


class SurfaceNotFoundError(SurfaceRegistryError):
    """Surface id is not in the catalog."""


class SurfaceConflictError(SurfaceRegistryError):
    """Surface already exists."""


class SurfaceValidationError(SurfaceRegistryError):
    """Invalid id or request payload."""


class AgentNotOnSurfaceError(SurfaceRegistryError):
    """The agent may not be used on the surface."""


class SurfaceReadOnlyError(SurfaceRegistryError):
    """A built-in or a bundle's surface: not the tenant admin's to change."""


@dataclass(frozen=True)
class SurfaceRecord:
    """Catalog entry for a conversation surface / channel."""

    id: str
    display_name: str
    description: Optional[str]
    builtin: bool
    source: str
    created_at: str
    updated_at: str
    created_by: Optional[str] = None
    bundle_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "description": self.description,
            "builtin": self.builtin,
            "source": self.source,
            "bundle_id": self.bundle_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "created_by": self.created_by,
        }


def _builtin_record(surface_id: str) -> SurfaceRecord:
    meta = BUILTIN_SURFACES[surface_id]
    return SurfaceRecord(id=surface_id, display_name=meta["display_name"], description=meta.get("description"),
                         builtin=True, source=SOURCE_BUILTIN, created_at="", updated_at="", created_by="system")


def _record_from_row(row: SurfaceRow) -> SurfaceRecord:
    return SurfaceRecord(id=row.surface_id, display_name=row.display_name or row.surface_id,
                         description=row.description or None, builtin=False, source=row.source,
                         created_at=row.created_at, updated_at=row.updated_at,
                         created_by=row.created_by or None, bundle_id=row.bundle_id)


def validate_surface_id(value: str, *, field_name: str = "surface_id") -> str:
    """Normalize and validate a surface id: a bare slug, or a bundle's ``<bundle>.<slug>``."""
    candidate = (value or "").strip().lower()
    if not (ID_PATTERN.match(candidate) or QUALIFIED_ID_PATTERN.match(candidate)):
        raise SurfaceValidationError(
            f"Invalid {field_name}: {value!r}. Must match {ID_PATTERN.pattern} (lowercase, start with a "
            f"letter, letters/digits/underscores/hyphens, 2-63 chars), or <bundle>.<id> for a bundle's surface."
        )
    return candidate


def validate_bare_surface_id(value: str, *, field_name: str = "surface_id") -> str:
    """A bare surface id (no bundle prefix): what a tenant or a bundle author writes."""
    candidate = (value or "").strip().lower()
    if not ID_PATTERN.match(candidate):
        raise SurfaceValidationError(
            f"Invalid {field_name}: {value!r}. Must match {ID_PATTERN.pattern} (lowercase, start with a "
            f"letter, letters/digits/underscores/hyphens, 2-63 chars)."
        )
    return candidate


def qualify_bundle_surface_id(namespace: str, surface_id: str) -> str:
    """``<namespace>.<id>``: a bundle's surface as its installing tenants' catalogs hold it."""
    return f"{namespace}.{validate_bare_surface_id(surface_id)}"


def normalize_allowlist(ids: Optional[List[str]]) -> Optional[List[str]]:
    """
    Normalize an allow-list.

    Returns None meaning "all catalog surfaces". Empty input lists mean all.
    """
    if ids is None:
        return None
    cleaned: List[str] = []
    seen: Set[str] = set()
    for raw in ids:
        if not isinstance(raw, str):
            continue
        sid = raw.strip().lower()
        if not sid or sid in seen:
            continue
        validate_surface_id(sid)
        seen.add(sid)
        cleaned.append(sid)
    return cleaned or None


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client, get_sync_redis_client

    return get_portal_redis_client(REDIS_CLIENT_ID, sync_client=get_sync_redis_client(REDIS_CLIENT_ID))


def _text(value: Any) -> str:
    from motet.core.utils.redis_decode import redis_text

    return redis_text(value)


def _audit(command_type: str, tenant_id: str, actor: str, subject: str) -> None:
    """One Audit row for a change: who, when, whose and what (the record holds the rest)."""
    import uuid
    from datetime import datetime, timezone

    from motet.core.audit.events import record_api_action

    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": command_type, "task_id": f"surfaces:{subject}",
        "tenant_id": tenant_id, "principal_id": actor,
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }, strict=True)


def _project(redis: Any, record: SurfaceCatalogRecord, tenant_id: str) -> None:
    """Project after a write; the platform's reconcile repairs a projection that fails here."""
    try:
        project_surfaces(redis, record, tenant_id)
    except Exception as exc:
        logger.error("surfaces_project_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)


class SurfaceRegistry:
    """One tenant's surface catalog (built-ins plus its own and its bundles') and agent overrides."""

    def __init__(self, tenant_id: Optional[str], *, record: Optional[SurfaceCatalogRecord] = None,
                 redis: Any = None) -> None:
        tenant = normalize_tenant_id(tenant_id)
        if not tenant:
            raise SurfaceValidationError("A tenant is required for the surface catalog")
        self.tenant_id = tenant
        self._record_override = record
        self._redis_override = redis
        self._loaded: Optional[Tuple[Dict[str, SurfaceRow], Dict[str, Override]]] = None

    @property
    def record(self) -> SurfaceCatalogRecord:
        return self._record_override or get_surface_record()

    @property
    def redis(self) -> Any:
        if self._redis_override is None:
            self._redis_override = _redis()
        return self._redis_override

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def _load(self) -> Tuple[Dict[str, SurfaceRow], Dict[str, Override]]:
        """The tenant's rows and overrides: the projection, else the record, else (a seat) none."""
        if self._loaded is not None:
            return self._loaded
        from motet.core.records.catalog import CatalogUnavailable

        r = self.redis
        if r.get(revision_key(self.tenant_id)) is not None:
            rows = {_text(k): SurfaceRow.from_json(_text(v)) for k, v in (r.hgetall(catalog_key(self.tenant_id)) or {}).items()}
            overrides = {_text(k): decode_override(_text(v))
                         for k, v in (r.hgetall(allow_key(self.tenant_id)) or {}).items()}
        else:
            try:
                rows = {row.surface_id: row for row in self.record.surfaces(self.tenant_id)}
                overrides = self.record.overrides(self.tenant_id)
            except CatalogUnavailable:
                rows, overrides = {}, {}
        self._loaded = (rows, overrides)
        return self._loaded

    def list_surfaces(self) -> List[SurfaceRecord]:
        """Every surface in the tenant's catalog, built-ins included, sorted by id."""
        rows, _ = self._load()
        out = [_builtin_record(sid) for sid in BUILTIN_SURFACES]
        out.extend(_record_from_row(row) for row in rows.values())
        return sorted(out, key=lambda record: record.id)

    def get(self, surface_id: str) -> SurfaceRecord:
        """Get a surface by id. Raises SurfaceNotFoundError if missing."""
        sid = validate_surface_id(surface_id)
        if sid in BUILTIN_SURFACES:
            return _builtin_record(sid)
        row = self._load()[0].get(sid)
        if row is None:
            raise SurfaceNotFoundError(f"Surface not found: {sid}")
        return _record_from_row(row)

    def exists(self, surface_id: str) -> bool:
        """Return True if the surface id is in the tenant's catalog."""
        try:
            sid = validate_surface_id(surface_id)
        except SurfaceValidationError:
            return False
        return sid in BUILTIN_SURFACES or sid in self._load()[0]

    def get_agent_allowlist_overlay(self, qualified_agent_id: str) -> Tuple[bool, Optional[List[str]]]:
        """
        Return ``(found, allowlist)`` for an agent's override in this tenant.

        - ``found=False`` → no override; the agent's configured list applies
        - ``found=True, allowlist=None`` → the override allows every surface
        - ``found=True, allowlist=[...]`` → the override restricts to those ids
        """
        qid = (qualified_agent_id or "").strip()
        if not qid:
            raise SurfaceValidationError("qualified_agent_id is required")
        overrides = self._load()[1]
        if qid not in overrides:
            return False, None
        return True, normalize_allowlist(overrides[qid])

    # ------------------------------------------------------------------
    # Writes (the tenant's admin, through the API)
    # ------------------------------------------------------------------

    def _written(self) -> None:
        self._loaded = None
        _project(self.redis, self.record, self.tenant_id)

    def create(self, *, surface_id: str, display_name: Optional[str] = None, description: Optional[str] = None,
               created_by: Optional[str] = None) -> SurfaceRecord:
        """Create one of the tenant's own surfaces. Raises SurfaceConflictError if the id is taken."""
        sid = validate_bare_surface_id(surface_id)
        if sid in BUILTIN_SURFACES:
            raise SurfaceConflictError(f"Surface already exists: {sid} is built in")
        actor = (created_by or "").strip()
        row = SurfaceRow(tenant_id=self.tenant_id, surface_id=sid,
                         display_name=(display_name or sid).strip() or sid,
                         description=(description or "").strip(), source=SOURCE_TENANT)
        _audit(AUDIT_SURFACE_CREATE, self.tenant_id, actor, sid)
        if not self.record.create_surface(row, actor=actor):
            raise SurfaceConflictError(f"Surface already exists: {sid}")
        logger.info("surface_catalog_created", tenant_id=self.tenant_id, surface_id=sid, created_by=actor)
        self._written()
        return self.get(sid)

    def _own(self, surface_id: str) -> SurfaceRecord:
        existing = self.get(surface_id)
        if existing.builtin:
            raise SurfaceReadOnlyError(f"{existing.id} is a built-in surface; it cannot be changed")
        if existing.bundle_id:
            raise SurfaceReadOnlyError(
                f"{existing.id} is bundle {existing.bundle_id}'s surface; it follows the bundle's install")
        return existing

    def update(self, surface_id: str, *, display_name: Optional[str] = None, description: Optional[str] = None,
               actor: str = "") -> SurfaceRecord:
        """Update one of the tenant's own surfaces' display name and description."""
        existing = self._own(surface_id)
        row = SurfaceRow(
            tenant_id=self.tenant_id, surface_id=existing.id, source=SOURCE_TENANT,
            display_name=(display_name.strip() if display_name is not None else existing.display_name) or existing.id,
            description=(description.strip() if description is not None else (existing.description or "")),
        )
        _audit(AUDIT_SURFACE_UPDATE, self.tenant_id, actor, existing.id)
        if not self.record.update_surface(row):
            raise SurfaceNotFoundError(f"Surface not found: {existing.id}")
        logger.info("surface_catalog_updated", tenant_id=self.tenant_id, surface_id=existing.id)
        self._written()
        return self.get(existing.id)

    def delete(self, surface_id: str, *, actor: str = "") -> None:
        """Delete one of the tenant's own surfaces."""
        existing = self._own(surface_id)
        _audit(AUDIT_SURFACE_DELETE, self.tenant_id, actor, existing.id)
        if not self.record.delete_surface(self.tenant_id, existing.id):
            raise SurfaceNotFoundError(f"Surface not found: {existing.id}")
        logger.info("surface_catalog_deleted", tenant_id=self.tenant_id, surface_id=existing.id)
        self._written()

    def set_agent_allowlist(self, qualified_agent_id: str, surface_ids: Optional[List[str]], *,
                            clear: bool = False, actor: str = "") -> Optional[List[str]]:
        """
        Set or clear an agent's override in this tenant.

        ``clear=True`` removes it, so the agent's configured list applies.
        ``surface_ids`` None or empty stores "every surface". Listed ids must
        be in the tenant's catalog.
        """
        qid = (qualified_agent_id or "").strip()
        if not qid:
            raise SurfaceValidationError("qualified_agent_id is required")
        if clear:
            _audit(AUDIT_OVERRIDE_CLEAR, self.tenant_id, actor, qid)
            self.record.clear_override(self.tenant_id, qid)
            logger.info("surface_agent_allowlist_cleared", tenant_id=self.tenant_id, qualified_agent_id=qid)
            self._written()
            return None
        normalized = normalize_allowlist(surface_ids)
        if normalized:
            missing = [sid for sid in normalized if not self.exists(sid)]
            if missing:
                raise SurfaceValidationError(f"Unknown surface id(s) not in catalog: {', '.join(missing)}")
        _audit(AUDIT_OVERRIDE_SET, self.tenant_id, actor, qid)
        self.record.set_override(self.tenant_id, qid, normalized, actor=actor)
        logger.info("surface_agent_allowlist_set", tenant_id=self.tenant_id, qualified_agent_id=qid,
                    surface_ids=normalized)
        self._written()
        return normalized

    def clear_agent_allowlist(self, qualified_agent_id: str, *, actor: str = "") -> None:
        """Remove an agent's override so its configured list applies."""
        self.set_agent_allowlist(qualified_agent_id, None, clear=True, actor=actor)


def set_bundle_surfaces(tenant_id: str, bundle_id: str, entries: List[Dict[str, Any]], *, actor: str,
                        record: Optional[SurfaceCatalogRecord] = None, redis: Any = None) -> Dict[str, int]:
    """Make bundle ``bundle_id``'s surfaces in ``tenant_id`` exactly ``entries`` (its ``config/surfaces.yaml``).

    Each entry's ``id`` is the author's bare id and its ``namespace`` the
    bundle's; the catalog holds ``<namespace>.<id>``, sourced from the bundle. An empty list removes the bundle's surfaces (an
    uninstall). The platform calls this; the bundle's install is the
    tenant's approval. Returns ``{"created", "updated", "removed", "unchanged"}``.
    """
    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        raise SurfaceValidationError("A tenant is required for the surface catalog")
    rows: Dict[str, SurfaceRow] = {}
    for entry in entries:
        raw = str(entry.get("id") or "").strip()
        if not raw:
            continue
        namespace = str(entry.get("namespace") or "").strip()
        if not namespace:
            raise SurfaceValidationError(f"bundle {bundle_id!r} surface {raw!r} names no namespace")
        sid = qualify_bundle_surface_id(namespace, raw)
        rows[sid] = SurfaceRow(tenant_id=tenant, surface_id=sid, source=bundle_source(bundle_id),
                               display_name=str(entry.get("display_name") or raw).strip() or raw,
                               description=str(entry.get("description") or "").strip())
    rec = record or get_surface_record()
    counts = rec.replace_bundle_surfaces(tenant, bundle_id, list(rows.values()), actor=actor)
    logger.info("bundle_surfaces_set", tenant_id=tenant, bundle_id=bundle_id, surfaces=sorted(rows), **counts)
    if counts.get("created") or counts.get("updated") or counts.get("removed"):
        _project(redis if redis is not None else _redis(), rec, tenant)
    return counts


def require_existing_surface(surface_id: str, *, tenant_id: Optional[str] = None,
                             registry: Optional[SurfaceRegistry] = None) -> str:
    """Normalize a surface id and confirm it is in the tenant's catalog.

    Raises:
        SurfaceValidationError: invalid slug
        SurfaceNotFoundError: not in catalog
    """
    normalized = validate_surface_id(surface_id)
    reg = registry or SurfaceRegistry(tenant_id)
    if not reg.exists(normalized):
        raise SurfaceNotFoundError(f"Surface not found: {normalized}")
    return normalized


def resolve_effective_allowlist(
    *,
    qualified_agent_id: str,
    config_allowed_surface_ids: Optional[List[str]] = None,
    tenant_id: Optional[str] = None,
    registry: Optional[SurfaceRegistry] = None,
) -> Optional[List[str]]:
    """
    Resolve an agent's allow-list in a tenant.

    Returns None when the agent may use any catalog surface. The tenant's
    override wins over the agent's configured list. With neither a tenant
    nor a registry, the configured list.
    """
    if registry is None and normalize_tenant_id(tenant_id):
        registry = SurfaceRegistry(tenant_id)
    if registry is not None:
        found, overlay = registry.get_agent_allowlist_overlay(qualified_agent_id)
        if found:
            return overlay
    return normalize_allowlist(config_allowed_surface_ids)


def agent_may_use_surface(
    *,
    qualified_agent_id: str,
    surface_id: str,
    config_allowed_surface_ids: Optional[List[str]] = None,
    tenant_id: Optional[str] = None,
    registry: Optional[SurfaceRegistry] = None,
) -> bool:
    """Return True if the agent is allowed on the surface (catalog membership separate)."""
    allowed = resolve_effective_allowlist(
        qualified_agent_id=qualified_agent_id,
        config_allowed_surface_ids=config_allowed_surface_ids,
        tenant_id=tenant_id,
        registry=registry,
    )
    if allowed is None:
        return True
    try:
        sid = validate_surface_id(surface_id)
    except SurfaceValidationError:
        return False
    return sid in allowed


def agent_surface(surface_id: str, *, qualified_agent_id: str, agent_config: Any, tenant_id: str) -> str:
    """The surface id, normalized, when it is in ``tenant_id``'s catalog and the agent may use it.

    Raises ``SurfaceValidationError`` or ``SurfaceNotFoundError`` for a surface
    the catalog does not hold, ``AgentNotOnSurfaceError`` when the agent may
    not be used there. The chat route answers with the refusal, and an agent
    turn fails with it.
    """
    registry = SurfaceRegistry(tenant_id)
    surface = require_existing_surface(surface_id, registry=registry)
    raw = getattr(agent_config, "allowed_surface_ids", None) if agent_config is not None else None
    if not agent_may_use_surface(
        qualified_agent_id=qualified_agent_id,
        surface_id=surface,
        config_allowed_surface_ids=list(raw) if isinstance(raw, list) else None,
        registry=registry,
    ):
        raise AgentNotOnSurfaceError(f"Agent {qualified_agent_id} is not allowed on surface {surface}.")
    return surface
