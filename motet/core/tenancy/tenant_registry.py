"""
Motet - Tenant / Project Catalog Registry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The catalog of tenants and their projects (the units inside an
    organization that separate data and credentials): the source of truth
    for which projects a request may name, for manage-app scope selectors
    and CLI/API listing, distinct from JWT claim remapping
    (MOTET_TENANT_ID_MAP_JSON) and from ScopedRegistry visibility grants.
    Rows live in Postgres (``catalog.tenants``, ``catalog.projects``); the
    tenant's membership of ``motet:tenant:index`` is projected to Valkey for
    readers without a database login. The organization's record of each
    Lockbox service it narrows or defines (``catalog.tenant_services``) is
    kept here too, and projected for the tenant's seats
    (``service_records``, ``set_service_narrowing``,
    ``set_service_definition``, ``remove_service_definition``).

Dependencies:
    - re: ID slug validation
    - motet.core.tenancy.tenant_catalog_record: the record (Postgres)
    - motet.core.tenancy.tenant_projection: the tenant index projection
    - motet.core.tenancy.catalog_seed: the ``default`` project row and the
      seeded tenants (``ensure_defaults``)
    - motet.core.distributed.redis_manager: get_sync_redis_client
    - structlog: structured logging

Usage:
    from motet.core.tenancy.tenant_registry import TenantRegistry

    registry = TenantRegistry()
    registry.create_tenant(tenant_id="acme", name="Acme Corp")  # and acme/default
    registry.create_project(tenant_id="acme", project_id="research", name="Research")
    tenants = registry.list_tenants(include_projects=True)
    registry.set_service_narrowing("acme", "github", Narrowing(read_only=True), updated_by="ada")
    registry.set_service_definition("acme", "org_supabase", definition, mcp_server="supabase", updated_by="ada")
    registry.remove_service_definition("acme", "org_supabase")

Notes:
    - Reads and writes need ``MOTET_CATALOG_DATABASE_URL`` (the API, the
      platform worker, vault-init). Other processes read the projected
      ``motet:tenant:index`` through ``catalog_tenant_ids``.
    - ``motet:tenant:index`` holds every tenant with a catalog row or a
      compute domain.
    - ``update_tenant(status="disabled")`` disables a tenant (the platform's
      is refused); deleting one is ``tenant_purge.delete_tenant`` on the
      platform worker, not a registry call.
    - Every tenant has the project ``default`` (``DEFAULT_PROJECT_ID``):
      ``create_tenant`` creates it; ``delete_project`` refuses it and
      ``update_project`` refuses to disable it (a request that names no
      project works in ``default``, so disabling it would refuse them all).
    - ``ensure_defaults`` seeds ``platform`` and the local sample ``acme``
      through ``catalog_seed``; the migrator seeds ``platform`` alone on
      every stack.
    - Only a platform service is narrowed (``lockbox_services.Narrowing``),
      and a narrowing changes no definition and no revision.
    - An organization's own definition is stored under an ``org_`` id,
      validated as a template first; its revision is
      ``lockbox_services.next_revision``'s (raised when where a credential
      goes changes). Today a remote MCP server's setup writes one
      (``mcp_server`` names the server) and its removal deletes it.
    - Tenant ids ``motet``, ``imf``, and other shared first segments
      (``worker``, ``lock``, …) are reserved so ``{tenant}:…``
      cannot collide with ``motet:…`` / ElastiCache ``~{tenant}:*``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Set

import structlog

from motet.core.distributed.redis_manager import get_sync_redis_client
from motet.core.distributed.tenant_keys import (
    OPERATOR_TENANT_ID,
    PLATFORM_TENANT_ID,
    RESERVED_TENANT_IDS,
    SHARED_KEK_TENANTS,
    TENANT_ID_PATTERN,
    is_reserved_tenant_id,
)
from motet.core.tenancy.admin_data_access import DEFAULT_ADMIN_DATA_ACCESS, AdminDataAccess, parse_admin_data_access
from motet.core.tenancy.catalog_seed import (
    DEFAULT_PROJECT_ID,
    STACK_SEEDS,
    SAMPLE_SEED,
    create_default_project,
    seed_tenant,
)
from motet.core.tenancy.agent_accounts import agent_accounts_value, parse_agent_accounts
from motet.core.tenancy.project_sharing import DEFAULT_SHARING, ProjectSharing, parse_sharing
from motet.core.tenancy.tenant_catalog_record import TenantCatalogRecord, get_tenant_catalog_record
from motet.core.tenancy.tenant_projection import TENANT_INDEX_KEY, project_tenant
from motet.core.utils.redis_decode import redis_text
from motet.core.utils.timestamps import utcnow_iso

logger = structlog.get_logger(__name__)

REDIS_CLIENT_ID = "tenant_registry"

ID_PATTERN = TENANT_ID_PATTERN
VALID_STATUSES = frozenset({"active", "disabled"})

# Request-scoped sentinel meaning "every tenant the caller may see", used by
# APIs that can aggregate across the catalog. ID_PATTERN requires a leading
# alphanumeric, so this can never collide with a real tenant id.
ALL_TENANTS = "__all__"

# Tenants every stack has; neither is ever disabled or deleted.
STACK_TENANT_IDS = frozenset({PLATFORM_TENANT_ID, OPERATOR_TENANT_ID})

# Catch-all slug. Not a product org and not the platform's own tenant. Rejected on create.
FORBIDDEN_CATALOG_TENANT_IDS = frozenset({"default"})


def _mint_where_the_vault_is(what: str, tenant_id: str, mint: Callable[[str], Any]) -> bool:
    """Run ``mint`` for the tenant at provisioning, in a process that holds the vault (the API).

    A process in local vault mode (it resolves over HTTP) skips; a failure is
    logged, not raised, so the catalog entry stands.
    """
    import os

    if os.getenv("MOTET_VAULT_RESOLVE_URL", "").strip():
        return False
    try:
        mint(tenant_id)
        return True
    except Exception as exc:
        logger.warning(f"{what}_mint_failed", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__)
        return False


def _mint_tenant_kek(tenant_id: str) -> bool:
    """Create the tenant's KEK at provisioning (vault note §6.4).

    A Firecracker seat in lease mode holds no master key and cannot mint
    one, so a new tenant's first wake would fail as "tenant KEK not found";
    provisioning mints it where the vault is, and the lazy path still
    exists wherever the master key does.
    """
    def mint(tid: str) -> None:
        from motet.core.security.encryption_service import get_encryption_service

        get_encryption_service().get_tenant_key(tid)  # mints and stores when absent

    return _mint_where_the_vault_is("tenant_kek", tenant_id, mint)


def _mint_device_broker_key(tenant_id: str) -> bool:
    """Create the tenant's device broker key pair at provisioning; the first device registration mints it otherwise.

    Its devices register against the public half; the tenant's device
    broker seat reads the pair through its lease. The platform tenant has
    no people, so no devices.
    """
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    if is_platform_tenant_id(tenant_id):
        return False

    def mint(tid: str) -> None:
        from motet.core.devices.keys import ensure_broker_key
        from motet.core.security.vault_service import DistributedVaultService

        ensure_broker_key(DistributedVaultService(), tid)

    return _mint_where_the_vault_is("device_broker_key", tenant_id, mint)


class TenantRegistryError(Exception):
    """Base error for tenant catalog operations."""


class TenantNotFoundError(TenantRegistryError):
    """Tenant id is not in the catalog."""


class ProjectNotFoundError(TenantRegistryError):
    """Project id is not in the catalog for the given tenant."""


class TenantConflictError(TenantRegistryError):
    """Tenant already exists."""


class ProjectConflictError(TenantRegistryError):
    """Project already exists under the tenant."""


class TenantValidationError(TenantRegistryError):
    """Invalid id, status, or request payload."""


@dataclass(frozen=True)
class ProjectRecord:
    """Catalog entry for a project inside a tenant."""

    id: str
    tenant_id: str
    name: str
    status: str
    created_at: str
    updated_at: str
    description: Optional[str] = None
    file_sharing: ProjectSharing = DEFAULT_SHARING
    #: Who may share an authored workflow with the project (members, admins, off).
    workflow_sharing: ProjectSharing = DEFAULT_SHARING
    #: Whether members may give agents' own code in a workspace their Lockbox entries. Off unless an admin turns it on.
    agent_accounts: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "name": self.name,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "description": self.description,
            "file_sharing": self.file_sharing.value,
            "workflow_sharing": self.workflow_sharing.value,
            "agent_accounts": self.agent_accounts,
        }


@dataclass(frozen=True)
class TenantRecord:
    """Catalog entry for a tenant organization."""

    id: str
    name: str
    status: str
    created_at: str
    updated_at: str
    description: Optional[str] = None
    admin_data_access: AdminDataAccess = DEFAULT_ADMIN_DATA_ACCESS
    projects: Optional[List[ProjectRecord]] = None

    def to_dict(self, *, include_projects: bool = False) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "description": self.description,
            "admin_data_access": self.admin_data_access.value,
        }
        if include_projects or self.projects is not None:
            payload["projects"] = [m.to_dict() for m in (self.projects or [])]
        return payload


def catalog_tenant_ids(client: Any) -> List[str]:
    """Tenant ids in the catalog index, sorted. A failed read raises."""
    from motet.core.distributed.tenant_keys import smembers_ids

    raw = smembers_ids(client, TENANT_INDEX_KEY)
    ids = (redis_text(m) for m in raw)
    return sorted({i.strip() for i in ids if i.strip()})


def validate_catalog_id(value: str, *, field_name: str = "id") -> str:
    """Normalize and validate a tenant or project id slug."""
    candidate = (value or "").strip().lower()
    if not ID_PATTERN.match(candidate):
        raise TenantValidationError(
            f"Invalid {field_name}: {value!r}. Must match "
            f"{ID_PATTERN.pattern} (lowercase slug, 1-63 chars)."
        )
    if field_name == "tenant_id" and is_reserved_tenant_id(candidate):
        reserved = ", ".join(sorted(RESERVED_TENANT_IDS))
        raise TenantValidationError(
            f"Invalid tenant_id: {value!r}. Reserved (shared Valkey prefix): "
            f"{reserved}."
        )
    if field_name == "tenant_id" and candidate in SHARED_KEK_TENANTS:
        # The MCP discovery identity is a tenant id the platform uses (its KEK, its keys on the platform plane),
        # never an organization's.
        raise TenantValidationError(f"Invalid tenant_id: {value!r}. Reserved for the platform's MCP discovery identity.")
    return candidate


class TenantRegistry:
    """The tenant and project catalog: rows in Postgres, the tenant index projected to Valkey."""

    def __init__(self, redis_client: Optional[Any] = None, record: Optional[TenantCatalogRecord] = None) -> None:
        self._r = redis_client if redis_client is not None else get_sync_redis_client(REDIS_CLIENT_ID)
        self._record = record

    @property
    def record(self) -> TenantCatalogRecord:
        return self._record if self._record is not None else get_tenant_catalog_record()

    @staticmethod
    def _validate_status(status: Optional[str]) -> None:
        if status is not None and status not in VALID_STATUSES:
            raise TenantValidationError(
                f"Invalid status: {status!r}. Must be one of {sorted(VALID_STATUSES)}"
            )

    @staticmethod
    def _tenant_from_row(row: Dict[str, str]) -> TenantRecord:
        return TenantRecord(
            id=row["id"],
            name=row.get("name") or row["id"],
            status=row.get("status") or "active",
            created_at=row.get("created_at") or "",
            updated_at=row.get("updated_at") or "",
            description=row.get("description") or None,
            admin_data_access=parse_admin_data_access(row.get("admin_data_access")),
        )

    @staticmethod
    def _project_from_row(row: Dict[str, str]) -> ProjectRecord:
        return ProjectRecord(
            id=row["id"],
            tenant_id=row["tenant_id"],
            name=row.get("name") or row["id"],
            status=row.get("status") or "active",
            created_at=row.get("created_at") or "",
            updated_at=row.get("updated_at") or "",
            description=row.get("description") or None,
            file_sharing=parse_sharing(row.get("file_sharing")),
            workflow_sharing=parse_sharing(row.get("workflow_sharing")),
            agent_accounts=parse_agent_accounts(row.get("agent_accounts")),
        )

    @staticmethod
    def _tenant_row(record: TenantRecord) -> Dict[str, str]:
        return {
            "id": record.id,
            "name": record.name,
            "status": record.status,
            "description": record.description or "",
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "admin_data_access": record.admin_data_access.value,
        }

    @staticmethod
    def _project_row(record: ProjectRecord) -> Dict[str, str]:
        return {
            "tenant_id": record.tenant_id,
            "id": record.id,
            "name": record.name,
            "status": record.status,
            "description": record.description or "",
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "file_sharing": record.file_sharing.value,
            "workflow_sharing": record.workflow_sharing.value,
            "agent_accounts": agent_accounts_value(record.agent_accounts),
        }

    def create_tenant(
        self,
        *,
        tenant_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        status: str = "active",
    ) -> TenantRecord:
        """Create a tenant catalog entry and its ``default`` project. Raises TenantConflictError if exists.

        The tenant's working state is written to its own Valkey, so that
        Valkey must be reachable first: on a stack where each tenant has its
        own, ``core.provision_tenant`` starts it and then calls this. Called
        before that, this raises ``TenantValkeyUnmapped`` and writes nothing.
        """
        tid = self.check_new_tenant(tenant_id, status)
        from motet.core.records.change_log import built_marker_key

        # Reach the tenant's Valkey before the catalog row is written: a tenant with no Valkey of its own
        # yet must not be left with a record, no working state and no encryption key.
        self._r.exists(built_marker_key(tid))
        now = utcnow_iso()
        record = TenantRecord(
            id=tid,
            name=(name or tid).strip() or tid,
            status=status,
            created_at=now,
            updated_at=now,
            description=(description.strip() if description else None) or None,
        )
        if not self.record.create_tenant(self._tenant_row(record)):
            raise TenantConflictError(f"Tenant already exists: {tid}")
        create_default_project(self.record, tid)
        project_tenant(self._r, self.record, tid)
        # A new tenant has no record to restore: its working state is whole from the start.
        from motet.core.records.change_log import mark_built

        mark_built(self._r, tid)
        _mint_tenant_kek(tid)
        _mint_device_broker_key(tid)
        logger.info("tenant_catalog_created", tenant_id=tid)
        return record

    def check_new_tenant(self, tenant_id: str, status: str = "active") -> str:
        """The id a new tenant would take, validated: raises TenantValidationError, or TenantConflictError if taken."""
        tid = validate_catalog_id(tenant_id, field_name="tenant_id")
        if tid in FORBIDDEN_CATALOG_TENANT_IDS:
            raise TenantValidationError(
                f"Invalid tenant_id: {tid!r}. Use a real organization slug."
            )
        self._validate_status(status)
        if self.record.get_tenant(tid) is not None:
            raise TenantConflictError(f"Tenant already exists: {tid}")
        return tid

    def get_tenant(self, tenant_id: str, *, include_projects: bool = False) -> TenantRecord:
        """Get a tenant by id. Raises TenantNotFoundError if missing."""
        tid = validate_catalog_id(tenant_id, field_name="tenant_id")
        row = self.record.get_tenant(tid)
        if row is None:
            raise TenantNotFoundError(f"Tenant not found: {tid}")
        record = self._tenant_from_row(row)
        if include_projects:
            return replace(record, projects=[self._project_from_row(m) for m in self.record.list_projects(tid)])
        return record

    def set_admin_data_access(self, tenant_id: str, setting: AdminDataAccess) -> TenantRecord:
        """Set the organization's admin data access (the caller has recorded the change)."""
        existing = self.get_tenant(tenant_id)
        updated = replace(existing, admin_data_access=setting, updated_at=utcnow_iso())
        self.record.update_tenant(self._tenant_row(updated))
        logger.info("tenant_admin_data_access_set", tenant_id=updated.id, admin_data_access=setting.value)
        return updated

    def update_tenant(
        self,
        tenant_id: str,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        status: Optional[str] = None,
    ) -> TenantRecord:
        """Update mutable tenant fields."""
        existing = self.get_tenant(tenant_id)
        self._validate_status(status)
        if status == "disabled" and existing.id in STACK_TENANT_IDS:
            # Disabling ``operator`` would lock the staff out of every platform act.
            raise TenantValidationError(f"The {existing.id} tenant cannot be disabled")
        updated = replace(
            existing,
            name=(name.strip() if name is not None else existing.name) or existing.id,
            status=status if status is not None else existing.status,
            updated_at=utcnow_iso(),
            description=(description.strip() if description is not None else existing.description) or None,
        )
        self.record.update_tenant(self._tenant_row(updated))
        project_tenant(self._r, self.record, updated.id)
        if updated.status != existing.status:
            from motet.core.tenancy.tenant_status import forget_cached_status

            forget_cached_status(updated.id)
        logger.info("tenant_catalog_updated", tenant_id=updated.id, status=updated.status)
        return updated

    def list_tenants(
        self,
        *,
        include_projects: bool = False,
        status: Optional[str] = None,
        tenant_ids: Optional[Set[str]] = None,
    ) -> List[TenantRecord]:
        """List tenants, optionally filtered by id set and/or status."""
        self._validate_status(status)
        allowed = (
            {validate_catalog_id(t, field_name="tenant_id") for t in tenant_ids}
            if tenant_ids is not None
            else None
        )
        results: List[TenantRecord] = []
        for row in self.record.list_tenants():
            if allowed is not None and row["id"] not in allowed:
                continue
            record = self._tenant_from_row(row)
            if status is not None and record.status != status:
                continue
            if include_projects:
                record = replace(record, projects=[self._project_from_row(m) for m in self.record.list_projects(record.id)])
            results.append(record)
        return results

    def create_project(
        self,
        *,
        tenant_id: str,
        project_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        status: str = "active",
        file_sharing: ProjectSharing = DEFAULT_SHARING,
        workflow_sharing: ProjectSharing = DEFAULT_SHARING,
        agent_accounts: bool = False,
    ) -> ProjectRecord:
        """Create a project under an existing tenant."""
        tid = validate_catalog_id(tenant_id, field_name="tenant_id")
        mid = validate_catalog_id(project_id, field_name="project_id")
        self._validate_status(status)
        self.get_tenant(tid)
        now = utcnow_iso()
        record = ProjectRecord(
            id=mid,
            tenant_id=tid,
            name=(name or mid).strip() or mid,
            status=status,
            created_at=now,
            updated_at=now,
            description=(description.strip() if description else None) or None,
            file_sharing=file_sharing,
            workflow_sharing=workflow_sharing,
            agent_accounts=bool(agent_accounts),
        )
        if not self.record.create_project(self._project_row(record)):
            raise ProjectConflictError(f"Project already exists: {tid}/{mid}")
        project_tenant(self._r, self.record, tid)  # the project's sharing settings
        logger.info("project_catalog_created", tenant_id=tid, project_id=mid)
        return record

    def ensure_default_project(self, tenant_id: str) -> bool:
        """Create the tenant's ``default`` project when the tenant exists without it; True when created."""
        tid = validate_catalog_id(tenant_id, field_name="tenant_id")
        self.get_tenant(tid)
        return create_default_project(self.record, tid)

    def get_project(self, tenant_id: str, project_id: str) -> ProjectRecord:
        """Get a project under a tenant."""
        tid = validate_catalog_id(tenant_id, field_name="tenant_id")
        mid = validate_catalog_id(project_id, field_name="project_id")
        self.get_tenant(tid)
        row = self.record.get_project(tid, mid)
        if row is None:
            raise ProjectNotFoundError(f"Project not found: {tid}/{mid}")
        return self._project_from_row(row)

    def update_project(
        self,
        tenant_id: str,
        project_id: str,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        status: Optional[str] = None,
        file_sharing: Optional[ProjectSharing] = None,
        workflow_sharing: Optional[ProjectSharing] = None,
        agent_accounts: Optional[bool] = None,
    ) -> ProjectRecord:
        """Update mutable project fields. The ``default`` project cannot be disabled."""
        existing = self.get_project(tenant_id, project_id)
        self._validate_status(status)
        if existing.id == DEFAULT_PROJECT_ID and status not in (None, "active"):
            raise TenantValidationError("The default project cannot be disabled")
        updated = replace(
            existing,
            name=(name.strip() if name is not None else existing.name) or existing.id,
            status=status if status is not None else existing.status,
            updated_at=utcnow_iso(),
            description=(description.strip() if description is not None else existing.description) or None,
            file_sharing=file_sharing if file_sharing is not None else existing.file_sharing,
            workflow_sharing=workflow_sharing if workflow_sharing is not None else existing.workflow_sharing,
            agent_accounts=bool(agent_accounts) if agent_accounts is not None else existing.agent_accounts,
        )
        self.record.update_project(self._project_row(updated))
        project_tenant(self._r, self.record, updated.tenant_id)
        logger.info(
            "project_catalog_updated",
            tenant_id=updated.tenant_id,
            project_id=updated.id,
        )
        return updated

    def delete_project(self, tenant_id: str, project_id: str) -> None:
        """Delete a project from the catalog. The ``default`` project is refused."""
        tid = validate_catalog_id(tenant_id, field_name="tenant_id")
        mid = validate_catalog_id(project_id, field_name="project_id")
        if mid == DEFAULT_PROJECT_ID:
            raise TenantValidationError("The default project cannot be deleted")
        if not self.record.delete_project(tid, mid):
            self.get_tenant(tid)
            raise ProjectNotFoundError(f"Project not found: {tid}/{mid}")
        project_tenant(self._r, self.record, tid)
        logger.info("project_catalog_deleted", tenant_id=tid, project_id=mid)

    def service_records(self, tenant_id: str) -> Dict[str, Any]:
        """The organization's record of each Lockbox service it keeps one for
        (``lockbox_services.OrganizationRecord``), by service id, from the catalog. A row that does not parse
        raises: an admin is never shown a narrowing that is not the one in force."""
        from motet.core.security.lockbox_services import OrganizationRecord

        tid = validate_catalog_id(tenant_id, field_name="tenant_id")
        return {service_id: OrganizationRecord.from_json(service_id, raw)
                for service_id, raw in self.record.list_services(tid).items()}

    def set_service_narrowing(self, tenant_id: str, service_id: str, narrowing: Any, *, updated_by: str) -> Any:
        """Store the organization's narrowing of a service and project it; the record as stored.

        A platform service, or a token service the organization defined
        (not a remote MCP server's sign-in, which only its server uses). The
        record's definition and revision are kept: a narrowing changes
        neither. Raises ``TenantValidationError`` for any other service and
        ``TenantNotFoundError`` for an unknown tenant.
        """
        from motet.core.security.lockbox_services import OrganizationRecord, SOURCE_PLATFORM, service_definition

        tid = validate_catalog_id(tenant_id, field_name="tenant_id")
        self.get_tenant(tid)
        sid = (service_id or "").strip()
        found = service_definition(sid, None)
        existing = self.service_records(tid).get(sid)
        own = existing is not None and existing.definition is not None and not existing.mcp_server
        if (found is None or found.source != SOURCE_PLATFORM) and not own:
            raise TenantValidationError(f"{service_id!r} is not a platform service or one of the organization's token "
                                        "services, so there is nothing to narrow")
        stored = OrganizationRecord(
            service_id=sid, narrowing=narrowing,
            definition=existing.definition if existing is not None else None,
            revision=existing.revision if existing is not None else 0,
            updated_by=updated_by, updated_at=utcnow_iso(),
            mcp_server=existing.mcp_server if existing is not None else "",
            generation=existing.generation if existing is not None else "")
        self.record.put_service(tid, sid, stored.to_json(), updated_by)
        project_tenant(self._r, self.record, tid)
        logger.info("tenant_service_narrowed", tenant_id=tid, service_id=sid, updated_by=updated_by,
                    **narrowing.to_dict())
        return stored

    def set_service_definition(self, tenant_id: str, service_id: str, definition: Dict[str, Any], *,
                               mcp_server: str = "", updated_by: str) -> Any:
        """Store the organization's own definition of ``service_id`` and project it; the record as stored.

        ``service_id`` must be in the organization's id space and no platform
        template's, and ``definition`` must validate as a template
        (``lockbox_services.definition_template``). Its revision is
        ``next_revision``'s; the record's narrowing is kept. A definition
        made where there was none gets a new generation
        (``lockbox_services.new_generation``) and a change keeps it, so one
        removed and made again under the same id is never the definition
        anyone gave consent to. Raises
        ``TenantValidationError`` for either, ``TenantNotFoundError`` for an
        unknown tenant.
        """
        from motet.core.security.lockbox_services import (
            Narrowing,
            OrganizationRecord,
            definition_template,
            is_organization_id,
            new_generation,
            next_revision,
            service_definition,
        )

        tid = validate_catalog_id(tenant_id, field_name="tenant_id")
        self.get_tenant(tid)
        sid = (service_id or "").strip()
        if not is_organization_id(sid) or service_definition(sid, None) is not None:
            raise TenantValidationError(f"{service_id!r} is not an id the organization may define a service under")
        try:
            definition_template(sid, definition, mcp_server=mcp_server)
        except (ValueError, TypeError) as exc:
            raise TenantValidationError(f"The definition of {sid} is not valid: {exc}") from exc
        existing = self.service_records(tid).get(sid)
        if existing is not None and existing.definition is not None and existing.mcp_server != mcp_server:
            # One id, one kind of service: a remote server's sign-in never replaces a token service of the same id,
            # nor the other way round (each is removed its own way, with its members' entries).
            whose = f"the sign-in of the remote server {existing.mcp_server}" if existing.mcp_server else \
                "a token service the organization added"
            raise TenantValidationError(f"{sid} is already {whose}; remove it first")
        if (existing is not None and existing.definition is not None and not mcp_server
                and list(existing.definition.get("kinds") or []) != list(definition.get("kinds") or [])):
            # A token service never becomes a sign-in under its id, nor the other way round: each person's entry
            # is of one kind, and each is removed its own way.
            raise TenantValidationError(f"{sid} already takes {', '.join(existing.definition.get('kinds') or [])}; "
                                        "remove it first")
        stored = OrganizationRecord(
            service_id=sid, narrowing=existing.narrowing if existing is not None else Narrowing(),
            definition=dict(definition), revision=next_revision(existing, definition),
            updated_by=updated_by, updated_at=utcnow_iso(), mcp_server=mcp_server,
            generation=(existing.generation if existing is not None and existing.definition is not None
                        else new_generation()))
        if existing is not None and existing.definition == stored.definition and \
                existing.mcp_server == stored.mcp_server and existing.revision == stored.revision:
            return existing
        self.record.put_service(tid, sid, stored.to_json(), updated_by)
        project_tenant(self._r, self.record, tid)
        logger.info("tenant_service_defined", tenant_id=tid, service_id=sid, mcp_server=mcp_server,
                    revision=stored.revision, updated_by=updated_by)
        return stored

    def remove_service_definition(self, tenant_id: str, service_id: str, *, mcp_server: str = "") -> bool:
        """Delete the organization's record of its own service ``service_id`` and project the change; False when it
        had none. A platform service's narrowing is never removed here.

        ``mcp_server`` names whose definition the caller removes: a remote
        server's sign-in (its server) or a token service (""). A record of the
        other kind is refused (``TenantValidationError``): each is removed its
        own way, after its own Audit row, with its members' entries.
        """
        from motet.core.security.lockbox_services import is_organization_id

        tid = validate_catalog_id(tenant_id, field_name="tenant_id")
        sid = (service_id or "").strip()
        if not is_organization_id(sid):
            raise TenantValidationError(f"{service_id!r} is not one of the organization's own services")
        existing = self.service_records(tid).get(sid)
        if existing is not None and existing.definition is not None and existing.mcp_server != (mcp_server or ""):
            whose = f"the sign-in of the remote server {existing.mcp_server}" if existing.mcp_server else \
                "a token service the organization added"
            raise TenantValidationError(f"{sid} is {whose}; it is not removed this way")
        removed = self.record.delete_service(tid, sid)
        if removed:
            project_tenant(self._r, self.record, tid)
            logger.info("tenant_service_definition_removed", tenant_id=tid, service_id=sid)
        return bool(removed)

    def list_projects(
        self,
        tenant_id: str,
        *,
        status: Optional[str] = None,
    ) -> List[ProjectRecord]:
        """List projects for a tenant."""
        tid = validate_catalog_id(tenant_id, field_name="tenant_id")
        self.get_tenant(tid)
        self._validate_status(status)
        projects = [self._project_from_row(row) for row in self.record.list_projects(tid)]
        return [m for m in projects if status is None or m.status == status]

    def ensure_defaults(self) -> Dict[str, Any]:
        """
        Idempotently seed the local/dev catalog that matches compute:

        - ``platform`` — the platform's own tenant (same slug as the worker
          assignment; no people) and ``operator`` — the organization staff
          sign in to, where the platform role applies. The migrator seeds
          both on every stack, so they are normally present already.
        - ``acme`` — Keycloak sample org (``acme-user``), local stacks only

        Each gets its ``default`` project, written by ``catalog_seed`` (the
        migrator's seed). A tenant created here is projected to Valkey and
        gets its encryption key, as ``create_tenant`` does. Does not seed
        stub orgs without a worker pool. ``demo`` is a real product slug
        when provisioned; it is not invented here.

        Returns counts of newly created tenants and projects.
        """
        created = {"tenants": 0, "projects": 0}
        for seed in (*STACK_SEEDS, SAMPLE_SEED):
            tenant_created, project_created = seed_tenant(self.record, seed)
            created["tenants"] += int(tenant_created)
            created["projects"] += int(project_created)
            if tenant_created:
                project_tenant(self._r, self.record, seed.id)
                _mint_tenant_kek(seed.id)
                _mint_device_broker_key(seed.id)
        logger.info("tenant_catalog_defaults_ensured", **created)
        return created
