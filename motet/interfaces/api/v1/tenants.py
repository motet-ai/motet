"""
Motet - Tenants / Projects Catalog API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    REST API for the tenant catalog and the projects inside each tenant,
    plus tenant compute domains. Powers manage-app scope selectors and CLI
    catalog management. Domain endpoints (GET /domains, GET/POST/DELETE
    /{tenant_id}/domain) read the compute-domain registry directly and
    dispatch ``core.provision_tenant`` to the lifecycle worker for
    provisioning.

Dependencies:
    - fastapi: Router and HTTP exceptions
    - motet.core.tenancy.tenant_registry: TenantRegistry
    - motet.core.tenancy.tenant_domains: TenantDomainRegistry (compute domains)
    - motet.interfaces.api.shared.auth: get_authenticated_principal,
      is_platform_admin, require_platform_admin, require_tenant_admin
    - motet.interfaces.api.v1.providers: the provider policy writes

Usage:
    from motet.interfaces.api.v1.tenants import router

Notes:
    - Tenant mutations need the platform role
      (``motet-admin`` in ``operator``); a platform admin's change to a
      tenant's domain, record or projects is an ``api.platform_action`` row
      on that tenant's audit record
    - A tenant's admin (``tenant-admin``) creates, renames, disables,
      enables and deletes the projects of its own tenant (Manage's
      Organization settings); the ``default`` project cannot be disabled or
      deleted (400). Deleting a project needs it disabled (409), writes an
      Audit row first, and purges what it holds on the platform worker
      (``core.delete_project``, ``motet.core.tenancy.project_purge``)
    - Anyone else may list/get only their own tenant and its projects (and
      their own tenant's domain record)
    - Catalog is independent of JWT claim remapping
    - Every tenant has the project ``default``; creating a tenant creates it
    - Creating a tenant installs its starter MCP servers from its gallery
      (``STARTER_SERVERS`` unless the request names others or none) with
      their first review, and reports each; a failed install does not undo
      the tenant
      and deleting it is refused (400)
    - A project write drops the API's cached project status
      (``shared.projects``), so a disable takes effect at once here and
      within five seconds on any other API process
    - Provisioning a domain switches the tenant to fail-closed routing; delete
      returns it to shared routing
    - Setting a tenant's status to ``disabled`` refuses its principals and
      its work everywhere (``motet.core.tenancy.tenant_status``) and releases
      its seats; ``active`` restores it
    - ``PUT`` / ``DELETE /{tenant_id}/provider-policy`` set or drop a tenant's
      override of the platform's provider terms (platform admins); a
      tenant's admin may only set its own ``own_keys_only``
    - ``POST /{tenant_id}/key/rotate`` rotates the tenant's encryption key
      (platform admins; ``core.rotate_tenant_key``): routine, or with
      ``emergency`` an outage of that tenant while its search is re-keyed;
      an Audit row (``api.tenant_key_rotate``: routine or emergency, and
      the reason) is written first, and nothing rotates without it
    - A domain's ``workspace_storage_gib`` is the operator's plan for its
      kept workspaces' storage; ``PUT /{tenant_id}/workspace-storage`` is
      the tenant admin's lower limit
    - ``PUT /{tenant_id}/workspace-retire-max`` is the tenant admin's most
      days a person's own workspace is kept unused (0 for the platform's)
    - ``PUT /{tenant_id}/audit-retention`` is the tenant admin's days its
      audit rows are kept, between 30 and ``MOTET_AUDIT_RETENTION_MAX_DAYS``
      or 0 for the platform's (an Audit row first)
    - ``PUT /{tenant_id}/keep-awake`` is the tenant admin's keep-awake
      setting: whether people may keep a chat's workspace running while
      the rest of the organization sleeps, and for at most how many hours
      (an Audit row first). Disabling a tenant ends its keep-awakes before
      its seats are released
    - ``GET /plans`` lists every organization's plan from the stored
      record (a sleeping tenant is listed, not woken)
    - ``GET`` / ``PATCH /{tenant_id}/plan`` read and change an
      organization's plan (tier, seat budget, largest size class, most seats
      per package) alone, platform admins only: nothing else on the domain
      moves, a seat budget below the seats that always run is refused, and
      an admin's seat budget limit above the new plan is cleared
    - A domain's ``valkey_keep_awake`` (platform admins, through the
      provision body) keeps the tenant's own Valkey from sleeping however
      quiet it is; omitted keeps the current setting
"""

from __future__ import annotations

import asyncio

from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, normalize_tenant_id
from typing import Any, Dict, List, Literal, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
import structlog

from ..shared.auth import (
    is_platform_admin,
    get_authenticated_principal,
    require_platform_admin,
    require_tenant_admin,
)
from ..shared.platform_actions import note_platform_action
from ..shared.projects import forget_project_status
from ....core.tenancy.admin_data_access import parse_admin_data_access
from ....core.tenancy.project_sharing import ProjectSharing
from ....core.tenancy.tenant_registry import (
    ProjectConflictError,
    ProjectNotFoundError,
    ProjectRecord,
    TenantConflictError,
    TenantNotFoundError,
    TenantRecord,
    TenantRegistry,
    TenantValidationError,
    validate_catalog_id,
)
from ....core.types import Principal
from ....core.models.provider_policy import PolicyDocument
from .providers import PolicyResponse

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/tenants", tags=["tenants"])


def _registry() -> TenantRegistry:
    return TenantRegistry()


def _require_admin(principal: Principal, tenant_id: Optional[str] = None) -> None:
    """403 unless a platform admin; a change to ``tenant_id`` goes on that tenant's audit record."""
    require_platform_admin(principal, detail="Tenant catalog mutations need the platform role")
    note_platform_action(principal, tenant_id)


def _require_project_admin(principal: Principal, tenant_id: str) -> None:
    """403 unless the caller administers ``tenant_id`` (its ``tenant-admin``, or a platform admin)."""
    require_tenant_admin(principal, tenant_id)
    note_platform_action(principal, tenant_id)


def _assert_tenant_readable(principal: Principal, tenant_id: str) -> None:
    if is_platform_admin(principal):
        return
    caller = normalize_tenant_id(principal.tenant_id)
    target = normalize_tenant_id(tenant_id)
    if not caller or caller != target:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to access this tenant",
        )


class TenantCreateRequest(BaseModel):
    """Create a tenant in the catalog."""

    id: str = Field(
        ...,
        description="Tenant id slug (lowercase)",
        json_schema_extra={"example": "acme"},
    )
    name: Optional[str] = Field(
        None,
        description="Display name (defaults to id)",
        json_schema_extra={"example": "Acme Corp"},
    )
    description: Optional[str] = Field(
        None,
        description="Optional description",
        json_schema_extra={"example": "Acme production organization"},
    )
    status: str = Field(
        default="active",
        description="active or disabled",
        json_schema_extra={"example": "active"},
    )
    admin_email: Optional[str] = Field(
        None,
        max_length=320,
        description="The organization's first admin: they are mailed an invitation and made its admin when "
                    "they accept",
        json_schema_extra={"example": "ada@acme.example"},
    )
    starter_servers: Optional[List[str]] = Field(
        None,
        description="The operator's MCP servers to install with their first review once it is created (every tool "
                    "that fits on, its calls running until an admin makes them wait for approval); the starter set "
                    "(google_workspace, playwright) when omitted, none for []",
        json_schema_extra={"example": ["google_workspace", "playwright"]},
    )


class TenantUpdateRequest(BaseModel):
    """Update mutable tenant fields."""

    name: Optional[str] = Field(
        None,
        description="Display name",
        json_schema_extra={"example": "Acme Corporation"},
    )
    description: Optional[str] = Field(
        None,
        description="Optional description",
        json_schema_extra={"example": "Updated description"},
    )
    status: Optional[str] = Field(
        None,
        description=(
            "active or disabled. A disabled tenant's users and service accounts are refused, nothing is "
            "dispatched or woken for it, its schedules wait and its seats are released; its data is kept, "
            "and setting active restores it"
        ),
        json_schema_extra={"example": "disabled"},
    )


class ProjectCreateRequest(BaseModel):
    """Create a project inside a tenant."""

    id: str = Field(
        ...,
        description="Project id slug (lowercase)",
        json_schema_extra={"example": "research"},
    )
    name: Optional[str] = Field(
        None,
        description="Display name (defaults to id)",
        json_schema_extra={"example": "Research"},
    )
    description: Optional[str] = Field(
        None,
        description="Optional description",
        json_schema_extra={"example": "Research team agents and memory"},
    )
    status: str = Field(
        default="active",
        description="active or disabled",
        json_schema_extra={"example": "active"},
    )
    file_sharing: Literal["members", "admins", "off"] = Field(
        default="members",
        description="Who may share a file with the project: any member (their own files), only tenant admins, or nobody",
        json_schema_extra={"example": "members"},
    )
    workflow_sharing: Literal["members", "admins", "off"] = Field(
        default="members",
        description=(
            "Who may share an authored workflow with the project: any member (their own workflows), only tenant "
            "admins, or nobody"
        ),
        json_schema_extra={"example": "members"},
    )
    agent_accounts: bool = Field(
        default=False,
        description=(
            "Whether members may give the agent's own code in a workspace their accounts (their Lockbox entries). "
            "Off unless set."
        ),
        json_schema_extra={"example": False},
    )


class ProjectUpdateRequest(BaseModel):
    """Update mutable project fields."""

    name: Optional[str] = Field(
        None,
        description="Display name",
        json_schema_extra={"example": "Research"},
    )
    description: Optional[str] = Field(
        None,
        description="Optional description",
        json_schema_extra={"example": "Research team agents and memory"},
    )
    status: Optional[str] = Field(
        None,
        description="active or disabled; a disabled project refuses requests that name it",
        json_schema_extra={"example": "active"},
    )
    file_sharing: Optional[Literal["members", "admins", "off"]] = Field(
        None,
        description=(
            "Who may share a file with the project: any member (their own files), only tenant admins, or nobody. "
            "Changing it unshares nothing."
        ),
        json_schema_extra={"example": "admins"},
    )
    workflow_sharing: Optional[Literal["members", "admins", "off"]] = Field(
        None,
        description=(
            "Who may share an authored workflow with the project: any member (their own workflows), only tenant "
            "admins, or nobody. Changing it unshares nothing."
        ),
        json_schema_extra={"example": "admins"},
    )
    agent_accounts: Optional[bool] = Field(
        None,
        description=(
            "Whether members may give the agent's own code in a workspace their accounts (their Lockbox entries). "
            "Turning it off stops every such use in the project and keeps what each person chose, so turning it "
            "on again restores it."
        ),
        json_schema_extra={"example": True},
    )


class ProjectResponse(BaseModel):
    """Project catalog entry: a project inside a tenant."""

    id: str = Field(..., description="Project id", json_schema_extra={"example": "default"})
    tenant_id: str = Field(
        ..., description="Parent tenant id", json_schema_extra={"example": "acme"}
    )
    name: str = Field(
        ..., description="Display name", json_schema_extra={"example": "Default"}
    )
    status: str = Field(
        ..., description="active or disabled", json_schema_extra={"example": "active"}
    )
    created_at: str = Field(
        ...,
        description="ISO creation timestamp",
        json_schema_extra={"example": "2026-07-27T12:00:00+00:00"},
    )
    updated_at: str = Field(
        ...,
        description="ISO update timestamp",
        json_schema_extra={"example": "2026-07-27T12:00:00+00:00"},
    )
    description: Optional[str] = Field(
        None,
        description="Optional description",
        json_schema_extra={"example": "Research team agents and memory"},
    )
    file_sharing: str = Field(
        default="members",
        description="Who may share a file with the project: members, admins or off",
        json_schema_extra={"example": "members"},
    )
    workflow_sharing: str = Field(
        default="members",
        description="Who may share an authored workflow with the project: members, admins or off",
        json_schema_extra={"example": "members"},
    )
    agent_accounts: bool = Field(
        default=False,
        description="Whether members may give the agent's own code in a workspace their accounts",
        json_schema_extra={"example": False},
    )


class TenantDeleteResponse(BaseModel):
    """What a tenant delete removed, and what it leaves for the operator."""

    tenant_id: str = Field(..., description="The deleted tenant", json_schema_extra={"example": "acme"})
    catalog_rows: Dict[str, int] = Field(
        default_factory=dict, description="Catalog rows deleted, per table",
        json_schema_extra={"example": {"catalog.schedules": 2, "catalog.tenants": 1}},
    )
    vault_rows: int = Field(0, description="Vault rows deleted, the tenant's encryption key among them",
                            json_schema_extra={"example": 7})
    change_log_rows: int = Field(0, description="Change-log rows deleted: its conversations, memories, vectors and "
                                 "bundle state", json_schema_extra={"example": 1200})
    artifact_objects: int = Field(0, description="Artifact objects deleted from the object store (payloads and "
                                  "their metadata)", json_schema_extra={"example": 40})
    seats: Dict[str, Any] = Field(default_factory=dict, description="Seats discarded (running or released, with their snapshots and a workspace's volume), snapshots forgotten, and errors")
    valkey: Dict[str, Any] = Field(default_factory=dict, description="Valkey keys, locators and search indexes removed")
    errors: List[str] = Field(default_factory=list, description="Steps that failed; running the delete again retries them")
    identity_organization: str = Field(
        "", description="The tenant's organization in the identity provider: removed, none, not configured, or kept "
                        "(the reason is in errors); its people's accounts are never deleted",
        json_schema_extra={"example": "removed"})
    note: str = Field("", description="What the delete leaves in the identity provider",
                      json_schema_extra={"example": "Its people's accounts in the identity provider are kept."})


class TenantResponse(BaseModel):
    """Tenant catalog entry."""

    id: str = Field(..., description="Tenant id", json_schema_extra={"example": "acme"})
    name: str = Field(
        ..., description="Display name", json_schema_extra={"example": "Acme Corp"}
    )
    status: str = Field(
        ..., description="active or disabled", json_schema_extra={"example": "active"}
    )
    created_at: str = Field(
        ...,
        description="ISO creation timestamp",
        json_schema_extra={"example": "2026-07-27T12:00:00+00:00"},
    )
    updated_at: str = Field(
        ...,
        description="ISO update timestamp",
        json_schema_extra={"example": "2026-07-27T12:00:00+00:00"},
    )
    description: Optional[str] = Field(
        None,
        description="Optional description",
        json_schema_extra={"example": "Acme production organization"},
    )
    admin_data_access: str = Field(
        "with_reason",
        description="Whether the organization's admins may read members' private files, memories and "
                    "conversations inside a case or with a reason (with_reason) or not at all (off)",
        json_schema_extra={"example": "with_reason"},
    )
    projects: Optional[List[ProjectResponse]] = Field(
        None,
        description="Nested projects when include_projects=true",
    )
    identity_organization: Optional[str] = Field(
        None,
        description="On create: what happened to the organization in the identity provider (created, already "
                    "there, not configured, or the reason it failed); the tenant is created either way",
        json_schema_extra={"example": "created"},
    )
    admin_invitation: Optional[str] = Field(
        None,
        description="On create with admin_email: sent, or the reason the invitation was not sent",
        json_schema_extra={"example": "sent"},
    )
    starter_servers: Optional[Dict[str, str]] = Field(
        None,
        description="On create: each starter MCP server and what happened (installed, not offered here, or the "
                    "reason it failed); the organization is created either way",
        json_schema_extra={"example": {"google_workspace": "installed", "playwright": "installed"}},
    )


class AdminDataAccessRequest(BaseModel):
    """Change the organization's admin data access setting."""

    admin_data_access: Literal["with_reason", "off"] = Field(
        ..., description="with_reason: admins read members' private data inside a case or with a reason; "
                         "off: nobody but the person reads it",
        json_schema_extra={"example": "off"},
    )
    reason: str = Field(..., min_length=5, max_length=500, description="Why, kept on the Audit row",
                        json_schema_extra={"example": "Works council agreement, 2026-10"})


class WorkspaceStorageRequest(BaseModel):
    """The organization's own limit on the storage its kept workspaces use."""

    limit_gib: int = Field(
        ..., ge=0, description="GiB its kept workspaces may use, at most its plan; 0 for the plan",
        json_schema_extra={"example": 10},
    )


class SeatBudgetRequest(BaseModel):
    """The organization's own limit on the memory its running seats hold at once."""

    limit_gib: int = Field(
        ..., ge=0, description="GiB its running seats may hold at once, at most its plan; 0 for the plan",
        json_schema_extra={"example": 12},
    )


class ScheduleLimitsRequest(BaseModel):
    """The organization's own limits on how many schedules that can still run a person and the organization may have."""

    per_person: Optional[int] = Field(
        ..., ge=0, description="The most schedules a person may have, at most the plan's; 0 allows none; null for the plan's",
        json_schema_extra={"example": 20},
    )
    per_organization: Optional[int] = Field(
        ..., ge=0, description="The most schedules the organization may have, at most the plan's; null for the plan's",
        json_schema_extra={"example": 500},
    )


class TenantPlanRequest(BaseModel):
    """A change to an organization's plan; a field left out keeps its value, and nothing else on the domain moves."""

    tier: Optional[str] = Field(
        default=None,
        description="The organization's tier, whose plan settings apply to every field left at its tier's",
        json_schema_extra={"example": "pro"},
    )
    seat_budget_gib: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "The class memory the organization's running seats may hold at once, in GiB; 0 for its tier's "
            "(MOTET_SEAT_BUDGET_GIB_BY_TIER, else 16)"
        ),
        json_schema_extra={"example": 32},
    )
    max_size_class: Optional[str] = Field(
        default=None,
        description=(
            "The largest size class the organization may choose for a package's seats: small, medium, large or "
            "xlarge; empty for its tier's (MOTET_PLAN_MAX_SIZE_CLASS, else large)"
        ),
        json_schema_extra={"example": "xlarge"},
    )
    max_package_seats: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "The most seats the organization may run one package on; 0 for its tier's "
            "(MOTET_PLAN_MAX_PACKAGE_SEATS, else 4)"
        ),
        json_schema_extra={"example": 8},
    )
    schedules_per_person: Optional[int] = Field(
        default=None, ge=0,
        description="The most schedules that can still run one person may have; 0 for the platform's (50)",
        json_schema_extra={"example": 100},
    )
    schedules_per_organization: Optional[int] = Field(
        default=None, ge=0,
        description="The most schedules that can still run the organization may have; 0 for the platform's (2,000)",
        json_schema_extra={"example": 5000},
    )


class PlanValues(BaseModel):
    """A plan's values as they apply: a tier's, or an organization's with its overrides."""

    tier: str = Field(..., description="The tier", json_schema_extra={"example": "standard"})
    seat_budget_gib: int = Field(
        ..., description="GiB the running seats may hold at once", json_schema_extra={"example": 16}
    )
    max_size_class: str = Field(
        ..., description="The largest size class for a package's seats", json_schema_extra={"example": "large"}
    )
    max_package_seats: int = Field(
        ..., description="The most seats one package may run on", json_schema_extra={"example": 4}
    )


class TenantPlanSummary(BaseModel):
    """An organization's plan: its tier, its own values, what applies and its admin's seat budget limit."""

    tenant_id: str = Field(..., description="Tenant id", json_schema_extra={"example": "acme"})
    tier: str = Field(..., description="The organization's tier", json_schema_extra={"example": "standard"})
    seat_budget_gib: int = Field(
        ..., description="The organization's own seat budget in GiB; 0 means its tier's",
        json_schema_extra={"example": 0},
    )
    max_size_class: str = Field(
        ..., description="The organization's own largest class; empty means its tier's",
        json_schema_extra={"example": ""},
    )
    max_package_seats: int = Field(
        ..., description="The organization's own most seats per package; 0 means its tier's",
        json_schema_extra={"example": 0},
    )
    applies: PlanValues = Field(..., description="The plan as it applies: its overrides, else its tier's values")
    seat_budget_limit_gib: int = Field(
        ..., description="The organization admin's lower limit on the seat budget in GiB; 0 means the plan",
        json_schema_extra={"example": 0},
    )
    schedule_caps: "ScheduleCapsView" = Field(..., description="How many schedules a person and the organization may have")


class ScheduleCapsView(BaseModel):
    """The schedule caps of an organization: what applies, its plan's, and its admin's lower limits."""

    per_person: int = Field(..., description="The most schedules that can still run a person may have now",
                            json_schema_extra={"example": 50})
    per_organization: int = Field(..., description="The most the organization may have now",
                                  json_schema_extra={"example": 2000})
    plan_per_person: int = Field(..., description="The plan's cap per person (its own, else the platform's 50)",
                                 json_schema_extra={"example": 50})
    plan_per_organization: int = Field(..., description="The plan's cap for the organization (its own, else 2,000)",
                                       json_schema_extra={"example": 2000})
    limit_per_person: Optional[int] = Field(default=None, description="Its admin's lower limit per person; null for none",
                                            json_schema_extra={"example": None})
    limit_per_organization: Optional[int] = Field(default=None, description="Its admin's lower limit for the organization",
                                                  json_schema_extra={"example": None})


class TenantPlanListResponse(BaseModel):
    """Every organization's plan that has a compute domain, and each tier's values."""

    plans: List[TenantPlanSummary] = Field(..., description="One plan per organization with a compute domain")
    tiers: List[PlanValues] = Field(..., description="Each tier the operator's plan settings name, with its values")


class TenantPlanResponse(TenantPlanSummary):
    """An organization's plan: its tier, its own overrides, what applies, and every tier's values."""

    fixed_mib: Optional[int] = Field(
        default=None,
        description=(
            "MiB the organization's seats that always run hold, the least seat budget it may have; "
            "absent while its Valkey sleeps"
        ),
        json_schema_extra={"example": 5376},
    )
    tiers: List[PlanValues] = Field(..., description="Each tier the operator's plan settings name, with its values")
    size_classes: List[str] = Field(
        ..., description="The size classes a plan's largest class may be",
        json_schema_extra={"example": ["small", "medium", "large", "xlarge"]},
    )
    notes: List[str] = Field(
        default_factory=list,
        description="What a change did besides the fields it set, such as clearing the admin's limit",
        json_schema_extra={"example": []},
    )


class WorkspaceRetireMaxRequest(BaseModel):
    """The organization's most days a person's own workspace is kept unused."""

    max_days: int = Field(
        ..., ge=0, description="Days, at most the platform's (365); 0 for the platform's",
        json_schema_extra={"example": 180},
    )


class AuditRetentionRequest(BaseModel):
    """How long the organization's audit rows are kept."""

    days: int = Field(
        ..., ge=0,
        description="Days, between 30 and the platform's maximum (730 by default); 0 for the platform's default (365)",
        json_schema_extra={"example": 180},
    )


class KeepAwakeSettingRequest(BaseModel):
    """Whether the organization's people may keep a chat's workspace running, and for at most how long."""

    enabled: bool = Field(..., description="Whether people may keep a workspace running while the rest sleeps",
                          json_schema_extra={"example": True})
    cap_hours: int = Field(
        0, ge=0, le=24, description="The most hours one keep-awake lasts, at most 24; 0 for the default (8)",
        json_schema_extra={"example": 8})


class TenantListResponse(BaseModel):
    """List of tenants."""

    tenants: List[TenantResponse] = Field(
        ..., description="Tenant catalog entries"
    )
    is_platform_admin: bool = Field(
        ...,
        description="True when the caller may see the full catalog (a platform admin)",
    )


class ProjectListResponse(BaseModel):
    """List of projects for a tenant."""

    projects: List[ProjectResponse] = Field(..., description="Project catalog entries")


class EnsureDefaultsResponse(BaseModel):
    """Result of seeding default catalog entries."""

    created: Dict[str, int] = Field(
        ...,
        description="Counts of newly created tenants and projects",
        json_schema_extra={"example": {"tenants": 2, "projects": 2}},
    )


class TenantDomainProvisionRequest(BaseModel):
    """Provision (or refresh) a tenant compute domain."""

    tier: str = Field(
        default="standard",
        description="Capacity tier recorded on the domain (drives worker count and slot defaults)",
        json_schema_extra={"example": "standard"},
    )
    desired_workers: int = Field(
        default=1,
        description="Number of dedicated workers this tenant's pool should run",
        json_schema_extra={"example": 1},
    )
    slots_per_worker: int = Field(
        default=100,
        description="Concurrency slots each tenant worker advertises",
        json_schema_extra={"example": 100},
    )
    requests_per_minute: int = Field(
        default=0,
        description="Tenant-aggregate API request budget per minute (0 disables the aggregate limit)",
        json_schema_extra={"example": 600},
    )
    media_seats: int = Field(
        default=1,
        ge=1,
        description="How many media seats (video derivation) the tenant runs when media work arrives",
        json_schema_extra={"example": 1},
    )
    idle_ttl_seconds: int = Field(
        default=0,
        description=(
            "Seconds the tenant's seats may sit with no command in flight before "
            "they are released (0 = platform default; negative = never, always warm)"
        ),
        json_schema_extra={"example": 1800},
    )
    audit_retention_days: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "Days the tenant's command audit rows are kept (0 = platform default, 365); "
            "held between 30 days and the operator maximum (730 by default). Omitted keeps the tenant's current "
            "setting, which its admin may also change"
        ),
        json_schema_extra={"example": 365},
    )
    seat_log_retention_days: int = Field(
        default=0,
        ge=0,
        description="Days the tenant's seat logs are kept (0 = platform default, 14); held between 3 and 90 days",
        json_schema_extra={"example": 14},
    )
    user_grant_mode: Optional[str] = Field(
        default=None,
        description=(
            "User grants for this tenant: off, log or enforce; empty for the platform default. "
            "Omitted keeps the tenant's current mode"
        ),
        json_schema_extra={"example": "log"},
    )
    workspace_storage_gib: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "GiB the tenant's kept workspaces may use, its plan (0 = platform default, 20); its admin may set a "
            "lower limit. Omitted keeps the current plan"
        ),
        json_schema_extra={"example": 20},
    )
    valkey_keep_awake: Optional[bool] = Field(
        default=None,
        description=(
            "Keep the tenant's own Valkey awake however quiet the tenant is (its seats still start on demand). "
            "Off by default; omitted keeps the tenant's current setting."
        ),
        json_schema_extra={"example": True},
    )
    max_size_class: Optional[str] = Field(
        default=None,
        description=(
            "The largest size class the tenant may choose for a package's seats: small, medium, large or xlarge; "
            "empty for its tier's (MOTET_PLAN_MAX_SIZE_CLASS). Omitted keeps the tenant's current cap."
        ),
        json_schema_extra={"example": "large"},
    )
    max_package_seats: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "The most seats the tenant may run one package on; 0 for its tier's (MOTET_PLAN_MAX_PACKAGE_SEATS). "
            "Omitted keeps the tenant's current cap."
        ),
        json_schema_extra={"example": 4},
    )
    seat_budget_gib: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "The class memory the tenant's running seats may hold at once, in GiB; 0 for its tier's "
            "(MOTET_SEAT_BUDGET_GIB_BY_TIER, 16 by default). Omitted keeps the tenant's current budget."
        ),
        json_schema_extra={"example": 16},
    )
    timeout_seconds: int = Field(
        default=120,
        description="Seconds to wait for provisioning (includes discovery catalog copy)",
        json_schema_extra={"example": 120},
    )


class TenantDomainResponse(BaseModel):
    """Tenant compute-domain record."""

    tenant_id: str = Field(
        ..., description="Tenant id", json_schema_extra={"example": "acme"}
    )
    status: str = Field(
        ...,
        description="provisioning, ready, or suspended",
        json_schema_extra={"example": "ready"},
    )
    tier: str = Field(
        ..., description="Capacity tier", json_schema_extra={"example": "standard"}
    )
    desired_workers: int = Field(
        ...,
        description="Number of dedicated workers the tenant's pool should run",
        json_schema_extra={"example": 1},
    )
    slots_per_worker: int = Field(
        ...,
        description="Concurrency slots each tenant worker advertises",
        json_schema_extra={"example": 100},
    )
    requests_per_minute: int = Field(
        ...,
        description="Tenant-aggregate API request budget per minute (0 = disabled)",
        json_schema_extra={"example": 600},
    )
    catalog_version: int = Field(
        ...,
        description="Platform discovery-catalog version materialized into the tenant catalog",
        json_schema_extra={"example": 3},
    )
    user_grant_mode: str = Field(
        default="",
        description="The tenant's user grant mode (off, log, enforce); empty means the platform default",
        json_schema_extra={"example": "log"},
    )
    audit_retention_days: int = Field(
        default=0,
        description="Days the tenant's command audit rows are kept; 0 means the platform default",
        json_schema_extra={"example": 365},
    )
    seat_log_retention_days: int = Field(
        default=0,
        description="Days the tenant's seat logs are kept; 0 means the platform default (14)",
        json_schema_extra={"example": 14},
    )
    workspace_storage_gib: int = Field(
        default=0,
        description="GiB the tenant's kept workspaces may use by its plan; 0 means the platform default (20)",
        json_schema_extra={"example": 20},
    )
    workspace_storage_limit_gib: int = Field(
        default=0,
        description="The tenant admin's lower limit on that, in GiB; 0 means the plan",
        json_schema_extra={"example": 10},
    )
    workspace_retire_max_days: int = Field(
        default=0,
        description="The tenant admin's most days a person's own workspace is kept unused; 0 means the platform's (365)",
        json_schema_extra={"example": 180},
    )
    keep_awake_enabled: bool = Field(
        default=True,
        description="Whether the tenant's people may keep a chat's workspace running while the rest of it sleeps",
        json_schema_extra={"example": True},
    )
    keep_awake_cap_hours: int = Field(
        default=0,
        description="The tenant admin's most hours one keep-awake lasts; 0 means the default (8)",
        json_schema_extra={"example": 8},
    )
    valkey_keep_awake: bool = Field(
        default=False,
        description="Whether the tenant's own Valkey is kept awake however quiet the tenant is",
        json_schema_extra={"example": False},
    )
    max_size_class: str = Field(
        default="",
        description="The largest size class the tenant may choose for a package's seats; empty means its tier's",
        json_schema_extra={"example": "large"},
    )
    max_package_seats: int = Field(
        default=0,
        description="The most seats the tenant may run one package on; 0 means its tier's",
        json_schema_extra={"example": 4},
    )
    seat_budget_gib: int = Field(
        default=0,
        description="The class memory the tenant's running seats may hold at once by its plan, in GiB; 0 means its tier's",
        json_schema_extra={"example": 16},
    )
    seat_budget_limit_gib: int = Field(
        default=0,
        description="The tenant admin's lower limit on that, in GiB; 0 means the plan",
        json_schema_extra={"example": 12},
    )
    schedules_per_person: int = Field(
        default=0, description="The plan's cap on a person's schedules that can still run; 0 means the platform's (50)",
        json_schema_extra={"example": 0},
    )
    schedules_per_organization: int = Field(
        default=0, description="The plan's cap on the organization's schedules; 0 means the platform's (2,000)",
        json_schema_extra={"example": 0},
    )
    schedules_per_person_limit: Optional[int] = Field(
        default=None, description="The tenant admin's lower limit per person; null means the plan's",
        json_schema_extra={"example": None},
    )
    schedules_per_organization_limit: Optional[int] = Field(
        default=None, description="The tenant admin's lower limit for the organization; null means the plan's",
        json_schema_extra={"example": None},
    )
    created_at: str = Field(
        ...,
        description="ISO creation timestamp",
        json_schema_extra={"example": "2026-09-10T12:00:00+00:00"},
    )
    updated_at: str = Field(
        ...,
        description="ISO update timestamp",
        json_schema_extra={"example": "2026-09-10T12:00:00+00:00"},
    )
    assigned_workers: Optional[List[str]] = Field(
        None,
        description="Live worker ids assigned to this tenant (when include_workers=true)",
        json_schema_extra={"example": ["worker-acme-1"]},
    )


class TenantDomainListResponse(BaseModel):
    """List of tenant compute domains."""

    domains: List[TenantDomainResponse] = Field(
        ..., description="Provisioned tenant compute domains"
    )
    count: int = Field(
        ..., description="Number of provisioned domains", json_schema_extra={"example": 2}
    )
    blank_pool_workers: Optional[List[str]] = Field(
        default=None,
        description="Live blank checkout-pool worker ids (when include_workers=true)",
        json_schema_extra={"example": ["worker-blank-1"]},
    )


def _tenant_response(record: TenantRecord, *, include_projects: bool = False) -> TenantResponse:
    data = record.to_dict(include_projects=include_projects or record.projects is not None)
    projects_raw = data.pop("projects", None)
    projects = (
        [ProjectResponse(**m) for m in projects_raw] if projects_raw is not None else None
    )
    return TenantResponse(**data, projects=projects)


def _project_response(record: ProjectRecord) -> ProjectResponse:
    return ProjectResponse(**record.to_dict())


def _http_from_registry(exc: Exception) -> HTTPException:
    if isinstance(exc, TenantNotFoundError) or isinstance(exc, ProjectNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, TenantConflictError) or isinstance(exc, ProjectConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, TenantValidationError):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=f"Tenant catalog error: {exc}",
    )


@router.get(
    "",
    summary="List tenants",
    description="List tenants visible to the caller. Admins see all; others see only their tenant.",
    response_model=TenantListResponse,
    responses={
        200: {"description": "Tenant list"},
        401: {"description": "Authentication required"},
    },
)
async def list_tenants(
    include_projects: bool = Query(
        False,
        description="When true, nest projects under each tenant (for scope selectors)",
    ),
    status_filter: Optional[str] = Query(
        None,
        alias="status",
        description="Filter by status (active or disabled)",
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantListResponse:
    """List catalog tenants visible to the authenticated principal."""
    registry = _registry()
    can_all = is_platform_admin(principal)
    tenant_filter: Optional[Set[str]] = None
    if not can_all:
        if not principal.tenant_id:
            return TenantListResponse(tenants=[], is_platform_admin=False)
        try:
            tenant_filter = {
                validate_catalog_id(principal.tenant_id, field_name="tenant_id")
            }
        except TenantValidationError:
            return TenantListResponse(tenants=[], is_platform_admin=False)

    try:
        records = registry.list_tenants(
            include_projects=include_projects,
            status=status_filter,
            tenant_ids=tenant_filter,
        )
    except TenantValidationError as exc:
        raise _http_from_registry(exc) from exc

    return TenantListResponse(
        tenants=[
            _tenant_response(r, include_projects=include_projects) for r in records
        ],
        is_platform_admin=can_all,
    )


@router.post(
    "",
    summary="Create tenant",
    description="Create a tenant: its catalog entry and, where each tenant has its own Valkey, that Valkey and "
                "the default compute domain. Requires admin.",
    response_model=TenantResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Tenant created"},
        400: {"description": "Invalid payload"},
        403: {"description": "Admin required"},
        409: {"description": "Tenant already exists"},
    },
)
async def create_tenant(
    body: TenantCreateRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantResponse:
    """Create a tenant: its catalog entry, its organization in the identity provider, its first admin's
    invitation, and its starter MCP servers with their first review."""
    _require_admin(principal)
    registry = _registry()
    try:
        tid = registry.check_new_tenant(body.id, body.status)
        if await asyncio.to_thread(_has_no_valkey_yet, tid):
            # Each tenant has its own Valkey here, and a new one has none: provisioning starts it and creates
            # the catalog entry on it, with the default compute domain. Then the entry takes what was asked.
            await provision_tenant_domain(tid, TenantDomainProvisionRequest(), principal)
            record = registry.update_tenant(tid, name=(body.name or "").strip() or None,
                                            description=body.description,
                                            status=body.status if body.status != "active" else None)
        else:
            record = registry.create_tenant(
                tenant_id=tid,
                name=body.name,
                description=body.description,
                status=body.status,
            )
    except (TenantConflictError, TenantValidationError, TenantNotFoundError) as exc:
        raise _http_from_registry(exc) from exc
    people = await asyncio.to_thread(_set_up_people, record.id, record.name, body.admin_email, principal)
    wanted = STARTER_SERVERS if body.starter_servers is None else body.starter_servers
    started = await _install_starter_servers(record.id, list(wanted), principal) if wanted else {}
    return _tenant_response(record).model_copy(update={"starter_servers": started, **people})


def _has_no_valkey_yet(tenant_id: str) -> bool:
    """Whether ``tenant_id`` needs a Valkey of its own that does not exist yet (a stack of tenant Valkeys)."""
    from ....core.distributed.plane_router import TenantValkeyUnmapped, tenant_valkey_url

    try:
        tenant_valkey_url(tenant_id)
    except TenantValkeyUnmapped:
        return True
    return False


def _set_up_people(tenant_id: str, name: str, admin_email: Optional[str], principal: Principal) -> Dict[str, Any]:
    """Create the new tenant's organization in the identity provider and invite its first admin; what happened.

    Nothing here fails the create: the tenant exists either way, and a
    platform admin finishes by hand what could not be done (a stack with no
    people service account, an identity provider that is down, mail that
    cannot be sent).
    """
    from ....core.security.platform_roles import TENANT_ADMIN_ROLE
    from ....core.security.keycloak_organizations import KeycloakPeopleError, people_client
    from .people import InvitationRequest, invite_person

    email = (admin_email or "").strip()
    client = people_client()
    if client is None:
        return {"identity_organization": "not configured",
                "admin_invitation": "not sent: people management is not configured" if email else None}
    try:
        _org_id, created = client.ensure_organization(tenant_id, "" if name == tenant_id else name)
    except KeycloakPeopleError as exc:
        logger.error("tenant_identity_organization_failed", tenant_id=tenant_id, error=str(exc), status=exc.status,
                     exc_info=True)
        return {"identity_organization": f"failed: {exc}",
                "admin_invitation": "not sent: the organization was not created" if email else None}
    organization = "created" if created else "already there"
    if not email:
        return {"identity_organization": organization, "admin_invitation": None}
    try:
        invite_person(principal, tenant_id, InvitationRequest(email=email, roles=[TENANT_ADMIN_ROLE]))
    except HTTPException as exc:
        logger.warning("tenant_admin_invitation_not_sent", tenant_id=tenant_id, status=exc.status_code,
                       detail=str(exc.detail))
        return {"identity_organization": organization, "admin_invitation": f"not sent: {exc.detail}"}
    except Exception as exc:
        logger.error("tenant_admin_invitation_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return {"identity_organization": organization, "admin_invitation": f"not sent: {exc}"}
    return {"identity_organization": organization, "admin_invitation": "sent"}


#: The operator's MCP servers a new organization starts with unless it asks for others.
STARTER_SERVERS = ("google_workspace", "playwright")


async def _install_starter_servers(tenant_id: str, server_ids: List[str], principal: Principal) -> Dict[str, str]:
    """Install each starter server from the new organization's gallery with its first review; what happened to each.

    A server this stack does not offer is skipped, and a failed install is reported: the organization exists
    either way, and its admin installs the rest from the gallery.
    """
    from ....core.mcp.gallery import first_review, gallery_server, install
    from .mcp import deployer_for

    out: Dict[str, str] = {}
    for server_id in dict.fromkeys(server_ids):
        found = await asyncio.to_thread(gallery_server, tenant_id, server_id)
        if found is None or found["publisher"] != PLATFORM_TENANT_ID:
            out[server_id] = "not offered here"
            continue
        try:
            await install(deployer_for(principal), tenant_id, found, first_review(found), actor=principal.id)
            out[server_id] = "installed"
        except Exception as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            logger.error("tenant_starter_server_install_failed", tenant_id=tenant_id, server_id=server_id,
                         error=str(detail), exc_info=True)
            out[server_id] = f"failed: {detail}"
    return out


@router.post(
    "/ensure-defaults",
    summary="Seed local catalog tenants and projects",
    description=(
        "Idempotently create the platform and sample acme catalog entries, each with its default "
        "project. The migrator already seeds platform on every stack. Requires admin."
    ),
    response_model=EnsureDefaultsResponse,
    responses={
        200: {"description": "Defaults ensured"},
        403: {"description": "Admin required"},
    },
)
async def ensure_defaults(
    principal: Principal = Depends(get_authenticated_principal),
) -> EnsureDefaultsResponse:
    """Seed the local/dev catalog (platform + acme)."""
    _require_admin(principal)
    created = _registry().ensure_defaults()
    return EnsureDefaultsResponse(created=created)


# ---------------------------------------------------------------------------
# Tenant compute domains
# ---------------------------------------------------------------------------


def _domain_registry():
    from ....core.tenancy.tenant_domains import TenantDomainRegistry

    return TenantDomainRegistry()


def _domain_response(
    record: Any, assigned_workers: Optional[List[str]] = None
) -> TenantDomainResponse:
    return TenantDomainResponse(**record.to_dict(), assigned_workers=assigned_workers)


def _workers_by_assignment() -> tuple[Dict[str, List[str]], List[str]]:
    """Live worker ids grouped by tenant assignment, plus the blank pool."""
    from ....core.distributed.worker_readiness import get_readiness_service

    by_tenant: Dict[str, List[str]] = {}
    blank_pool: List[str] = []
    for wid, info in get_readiness_service().get_all_workers().items():
        assigned = getattr(info, "assigned_tenant_id", None)
        if assigned == "unassigned":
            blank_pool.append(wid)
        elif assigned and assigned != "platform":
            by_tenant.setdefault(assigned, []).append(wid)
    return by_tenant, sorted(blank_pool)


@router.get(
    "/domains",
    summary="List tenant compute domains",
    description=(
        "List every provisioned tenant compute domain (worker sizing, idle policy, "
        "request budget). Requires admin."
    ),
    response_model=TenantDomainListResponse,
    response_model_exclude_none=True,
    responses={
        200: {"description": "Domain list"},
        403: {"description": "Admin required"},
    },
)
async def list_tenant_domains(
    include_workers: bool = Query(
        False,
        description="When true, include live assigned worker ids per tenant and the blank pool",
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantDomainListResponse:
    """List all provisioned tenant compute domains."""
    _require_admin(principal)
    records = _domain_registry().list_domains()
    if not include_workers:
        return TenantDomainListResponse(
            domains=[_domain_response(r) for r in records], count=len(records)
        )
    try:
        by_tenant, blank_pool = _workers_by_assignment()
    except Exception as e:
        logger.warning("tenant_domain_worker_listing_failed", error=str(e))
        by_tenant, blank_pool = {}, []
    return TenantDomainListResponse(
        domains=[
            _domain_response(r, assigned_workers=sorted(by_tenant.get(r.tenant_id, [])))
            for r in records
        ],
        count=len(records),
        blank_pool_workers=blank_pool,
    )


@router.get(
    "/plans",
    summary="List every organization's plan",
    description=(
        "Every catalog organization's plan that has a compute domain: its tier, its own seat budget, largest size "
        "class and most seats per package (0 or empty for its tier's), the plan as it applies and its admin's seat "
        "budget limit, with each tier's values. Read from the stored record, so an organization whose Valkey "
        "sleeps is listed and not woken. Requires the platform role."
    ),
    response_model=TenantPlanListResponse,
    responses={
        200: {"description": "The plans"},
        403: {"description": "The platform role required"},
    },
)
async def list_tenant_plans(
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantPlanListResponse:
    """List every organization's plan for the Organizations page's Plan column."""
    require_platform_admin(principal, detail="An organization's plan is the operator's")

    def _read() -> TenantPlanListResponse:
        tenant_ids = [tenant.id for tenant in _registry().list_tenants()]
        domains = _domain_registry().stored_domains(tenant_ids)
        return TenantPlanListResponse(
            plans=[TenantPlanSummary(**_plan_summary(domains[tid])) for tid in sorted(domains)],
            tiers=_plan_tiers([record.tier for record in domains.values()]),
        )

    return await asyncio.to_thread(_read)


@router.get(
    "/{tenant_id}/domain",
    summary="Get tenant compute domain",
    description=(
        "Get one tenant's compute-domain record. Non-admins may only read their own tenant."
    ),
    response_model=TenantDomainResponse,
    response_model_exclude_none=True,
    responses={
        200: {"description": "Domain record"},
        403: {"description": "Not authorized"},
        404: {"description": "Tenant has no provisioned compute domain"},
    },
)
async def get_tenant_domain_endpoint(
    tenant_id: str,
    include_workers: bool = Query(
        False, description="When true, include live assigned worker ids"
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantDomainResponse:
    """Get the compute-domain record for one tenant."""
    from ....core.tenancy.tenant_domains import TenantDomainValidationError

    _assert_tenant_readable(principal, tenant_id)
    try:
        record = _domain_registry().get_domain(tenant_id)
    except TenantDomainValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant '{tenant_id}' has no provisioned compute domain",
        )
    assigned_workers: Optional[List[str]] = None
    if include_workers:
        try:
            by_tenant, _ = _workers_by_assignment()
            assigned_workers = sorted(by_tenant.get(record.tenant_id, []))
        except Exception as e:
            logger.warning(
                "tenant_domain_worker_listing_failed",
                tenant_id=tenant_id,
                error=str(e),
            )
    return _domain_response(record, assigned_workers=assigned_workers)


@router.post(
    "/{tenant_id}/domain",
    summary="Provision tenant compute domain",
    description=(
        "Provision (or refresh) a tenant's compute domain: writes the domain record, "
        "materializes the tenant's function-discovery catalog from the platform catalog, "
        "and marks the domain ready. Once provisioned, the tenant's commands route "
        "fail-closed to its assigned workers. Idempotent. Requires admin."
    ),
    response_model=TenantDomainResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Domain provisioned"},
        400: {"description": "Invalid tenant id or payload"},
        403: {"description": "Admin required"},
        408: {"description": "Provisioning timed out"},
        500: {"description": "Provisioning failed"},
    },
)
async def provision_tenant_domain(
    tenant_id: str,
    body: TenantDomainProvisionRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantDomainResponse:
    """
    Provision a tenant compute domain via the ``core.provision_tenant`` command.

    The command runs on the lifecycle management worker; this endpoint blocks
    until it completes (discovery catalog copy included).
    """
    import asyncio
    import uuid as _uuid

    _require_admin(principal, tenant_id)

    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.commands.distributed import DistributedCommand
    from ....core.workers import global_invoker

    DistributedCommand._ensure_commands_registered()
    reg = command_type_registry.get("core.provision_tenant")
    if reg is None or reg.data_class is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="provision_tenant command is not registered",
        )

    try:
        data_instance = reg.data_class.model_validate(
            {
                "tenant_id": tenant_id,
                "tier": body.tier,
                "desired_workers": body.desired_workers,
                "slots_per_worker": body.slots_per_worker,
                "requests_per_minute": body.requests_per_minute,
                "media_seats": body.media_seats,
                "idle_ttl_seconds": body.idle_ttl_seconds,
                "audit_retention_days": body.audit_retention_days,
                "seat_log_retention_days": body.seat_log_retention_days,
                "user_grant_mode": body.user_grant_mode,
                "workspace_storage_gib": body.workspace_storage_gib,
                "valkey_keep_awake": body.valkey_keep_awake,
                "max_size_class": body.max_size_class,
                "max_package_seats": body.max_package_seats,
                "seat_budget_gib": body.seat_budget_gib,
                "requested_by": principal.id or "",
            }
        )
    except Exception as ve:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid provision payload: {ve}",
        )

    task_id = str(_uuid.uuid4())
    # Address the platform role explicitly so TenantDomainFilter does not
    # empty the candidate set when the caller's JWT carries a product tenant.
    from ....core.workers.worker_utils import PLATFORM_TARGET as lifecycle_target
    # Provisioning is the platform's act; the admin is named as its principal.
    from ..shared.lifecycle_dispatch import lifecycle_command_identity

    project_id, envelope_tenant, principal_id = lifecycle_command_identity(principal)
    command = reg.implementation(
        task_id=task_id,
        conversation_id=f"tenant-domain-{task_id}",
        tenant_id=envelope_tenant,
        project_id=project_id,
        principal_id=principal_id,
        data=data_instance,
        target_worker_id=lifecycle_target,
        timeout_seconds=body.timeout_seconds,
    )

    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(
                global_invoker.execute_command,
                command,
                lifecycle_target,
            ),
            timeout=float(body.timeout_seconds),
        )
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=status.HTTP_408_REQUEST_TIMEOUT,
            detail=f"Tenant provisioning timed out after {body.timeout_seconds}s",
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Tenant provisioning dispatch failed: {e}",
        )

    if isinstance(result, dict) and result.get("status") == "error":
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "Tenant provisioning failed: "
                f"{result.get('message') or result.get('error') or result}"
            ),
        )

    # The platform worker may have just started and mapped the tenant's Valkey: this process must not go on
    # answering from a lookup it cached before that.
    from ....core.distributed.tenant_valkeys import forget_tenant_valkey_url

    forget_tenant_valkey_url(tenant_id)
    logger.info(
        "admin_audit",
        action="tenant_domain_provisioned",
        tenant_id=tenant_id,
        principal_id=principal.id,
    )

    record = _domain_registry().get_domain(tenant_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Provisioning reported success but no domain record was found",
        )
    return _domain_response(record)


@router.delete(
    "/{tenant_id}/domain",
    summary="Delete tenant compute domain",
    description=(
        "Remove a tenant's compute-domain record. The tenant returns to "
        "shared routing; assigned workers keep their assignment until recycled and "
        "the materialized discovery catalog keys are left in place. Requires admin."
    ),
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses={
        204: {"description": "Domain deleted"},
        400: {"description": "Invalid tenant id"},
        403: {"description": "Admin required"},
        404: {"description": "Tenant has no provisioned compute domain"},
    },
)
async def delete_tenant_domain(
    tenant_id: str,
    principal: Principal = Depends(get_authenticated_principal),
) -> Response:
    """Delete a tenant's compute-domain record (catalog entry itself is untouched)."""
    from ....core.tenancy.tenant_domains import TenantDomainValidationError

    _require_admin(principal, tenant_id)
    registry = _domain_registry()
    try:
        record = registry.get_domain(tenant_id)
        if record is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Tenant '{tenant_id}' has no provisioned compute domain",
            )
        registry.delete_domain(tenant_id)
    except TenantDomainValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    logger.info(
        "admin_audit",
        action="tenant_domain_deleted",
        tenant_id=tenant_id,
        principal_id=principal.id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{tenant_id}",
    summary="Get tenant",
    description="Get a tenant by id. Non-admins may only read their own tenant.",
    response_model=TenantResponse,
    responses={
        200: {"description": "Tenant"},
        403: {"description": "Not authorized"},
        404: {"description": "Not found"},
    },
)
async def get_tenant(
    tenant_id: str,
    include_projects: bool = Query(
        False, description="When true, include nested projects"
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantResponse:
    """Get one tenant from the catalog."""
    _assert_tenant_readable(principal, tenant_id)
    try:
        record = _registry().get_tenant(tenant_id, include_projects=include_projects)
    except (TenantNotFoundError, TenantValidationError) as exc:
        raise _http_from_registry(exc) from exc
    return _tenant_response(record, include_projects=include_projects)


@router.patch(
    "/{tenant_id}",
    summary="Update tenant",
    description=(
        "Update tenant display fields or status. Setting status to disabled also releases the tenant's "
        "seats. Requires admin."
    ),
    response_model=TenantResponse,
    responses={
        200: {"description": "Tenant updated"},
        400: {"description": "Invalid payload"},
        403: {"description": "Admin required"},
        404: {"description": "Not found"},
    },
)
async def update_tenant(
    tenant_id: str,
    body: TenantUpdateRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantResponse:
    """Update a tenant catalog entry; disabling it releases its seats."""
    _require_admin(principal, tenant_id)
    try:
        record = _registry().update_tenant(
            tenant_id,
            name=body.name,
            description=body.description,
            status=body.status,
        )
    except (TenantNotFoundError, TenantValidationError) as exc:
        raise _http_from_registry(exc) from exc
    if body.status == "disabled":
        await _end_disabled_tenant_keep_awakes(record.id, principal)
        await _release_disabled_tenant_seats(record.id, principal)
    return _tenant_response(record)


async def _end_disabled_tenant_keep_awakes(tenant_id: str, principal: Principal) -> None:
    """End the keep-awakes of a tenant just disabled, so its release takes those workspaces too. A failure is
    logged: each mark lapses at its end time anyway."""
    import asyncio

    from ....core.distributed.seats import keep_awake

    try:
        await asyncio.to_thread(keep_awake.end_all, tenant_id, by=principal.id, reason="the organization was disabled")
    except Exception as exc:
        logger.error("tenant_disable_keep_awake_end_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__)


async def _release_disabled_tenant_seats(tenant_id: str, principal: Principal) -> None:
    """Release every seat of a tenant just disabled. A failure is logged: the tenant stays disabled, and
    nothing dispatches to or wakes its seats, so the idle sweep releases any that remain."""
    from ..shared.lifecycle_dispatch import run_lifecycle_command

    try:
        await run_lifecycle_command(
            "core.release_tenant_seats", {"tenant_id": tenant_id, "keep": 0, "reason": "tenant disabled"},
            principal, timeout_seconds=180, action="tenant_disable_release",
        )
    except Exception as exc:
        logger.error("tenant_disable_release_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__)


@router.put(
    "/{tenant_id}/workspace-storage",
    summary="Limit the organization's workspace storage",
    description=(
        "Set how much storage the organization's kept workspaces may use, in GiB, at most its plan (0 for the plan). "
        "Once they use it a new workspace is refused with the cause; workspaces already made keep running. The "
        "organization's tenant admin or a platform admin."
    ),
    response_model=TenantDomainResponse,
    response_model_exclude_none=True,
    responses={
        200: {"description": "The domain with its new limit"},
        400: {"description": "Above the plan, or the tenant has no compute domain"},
        403: {"description": "The tenant's admin or the platform role required"},
    },
)
async def set_workspace_storage(
    tenant_id: str,
    body: WorkspaceStorageRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantDomainResponse:
    """Lower (or restore to the plan) the organization's workspace storage."""
    import asyncio

    from ....core.tenancy.tenant_domains import TenantDomainValidationError

    _require_project_admin(principal, tenant_id)
    try:
        record = await asyncio.to_thread(_domain_registry().set_workspace_storage_limit, tenant_id, body.limit_gib)
    except TenantDomainValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _domain_response(record)


@router.put(
    "/{tenant_id}/seat-budget",
    summary="Limit the organization's seat budget",
    description=(
        "Set how much memory the organization's running seats may hold at once, in GiB, at most its plan (0 for the "
        "plan). At the budget an MCP server, a workspace or a package's extra seat is refused with the cause; seats "
        "that always run (worker seats, media, the device broker and the organization's Valkey) and "
        "each package's first seat keep starting, and a limit below what the seats that always run hold is refused. "
        "The organization's tenant admin or a platform admin."
    ),
    response_model=TenantDomainResponse,
    response_model_exclude_none=True,
    responses={
        200: {"description": "The domain with its new limit"},
        400: {"description": "Above the plan, below the seats that always run, or the tenant has no compute domain"},
        403: {"description": "The tenant's admin or the platform role required"},
    },
)
async def set_seat_budget(
    tenant_id: str,
    body: SeatBudgetRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantDomainResponse:
    """Lower (or restore to the plan) the organization's seat budget."""
    import asyncio

    from ....core.tenancy.tenant_domains import TenantDomainValidationError

    _require_project_admin(principal, tenant_id)
    try:
        record = await asyncio.to_thread(_domain_registry().set_seat_budget_limit, tenant_id, body.limit_gib)
    except TenantDomainValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _domain_response(record)


@router.put(
    "/{tenant_id}/schedule-limits",
    summary="Limit how many schedules the organization's people and the organization have",
    description=(
        "Set the organization's own limits on how many schedules that can still run (active or paused) a person and "
        "the organization may have, at most its plan's caps (50 and 2,000 unless the operator's plan says other); 0 "
        "allows none, null takes a limit off. A bundle's declared schedules are not counted. Schedules already over a "
        "new limit stay and keep running; the next one made is refused. The organization's tenant admin or a "
        "platform admin; raising a cap is the operator's (the plan)."
    ),
    response_model=ScheduleCapsView,
    responses={
        200: {"description": "The caps that apply after the change"},
        400: {"description": "Above the plan's cap, or the tenant has no compute domain"},
        403: {"description": "The tenant's admin or the platform role required"},
    },
)
async def set_schedule_limits(
    tenant_id: str,
    body: ScheduleLimitsRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> ScheduleCapsView:
    """Lower (or restore to the plan) how many schedules the organization's people and the organization may have."""
    from ....core.tenancy.tenant_domains import TenantDomainValidationError

    _require_project_admin(principal, tenant_id)
    try:
        record = await asyncio.to_thread(_domain_registry().set_schedule_limits, tenant_id,
                                         per_person=body.per_person, per_organization=body.per_organization)
    except TenantDomainValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _schedule_caps_view(record)


def _plan_summary(record: Any) -> Dict[str, Any]:
    """A domain record's plan fields and the plan as it applies."""
    from ....core.bundles.seat_settings import plan_values

    return {
        "tenant_id": record.tenant_id,
        "tier": record.tier,
        "seat_budget_gib": record.seat_budget_gib,
        "max_size_class": record.max_size_class,
        "max_package_seats": record.max_package_seats,
        "applies": PlanValues(**plan_values(record)),
        "seat_budget_limit_gib": record.seat_budget_limit_gib,
        "schedule_caps": _schedule_caps_view(record),
    }


def _schedule_caps_view(record: Any) -> "ScheduleCapsView":
    from dataclasses import asdict

    from ....core.orchestration.scheduling.caps import caps

    return ScheduleCapsView(**asdict(caps(record)))


def _plan_tiers(extra: List[str]) -> List[PlanValues]:
    """Each tier the plan settings name, plus any of ``extra`` (tiers organizations are on) they do not."""
    from ....core.bundles.seat_settings import plan_tiers, tier_plan

    return [PlanValues(**tier_plan(tier)) for tier in sorted({*plan_tiers(), *extra})]


def _plan_response(record: Any, notes: Optional[List[str]] = None) -> TenantPlanResponse:
    """The plan view of a domain record: its overrides, what applies, the seats that always run and every tier."""
    from motet_sdk.seat_resources import PACKAGE_SIZE_CLASSES

    from ....core.distributed.seats.seat_budget import fixed_seats_mib
    from ....core.distributed.tenant_valkey_sleep import is_asleep_error

    fixed: Optional[int]
    try:
        fixed = sum(fixed_seats_mib(record.tenant_id, domain=record).values())
    except Exception as exc:
        if not is_asleep_error(exc):
            raise
        fixed = None  # its Valkey sleeps; reading the plan does not wake it
    return TenantPlanResponse(
        **_plan_summary(record),
        fixed_mib=fixed,
        tiers=_plan_tiers([record.tier]),
        size_classes=list(PACKAGE_SIZE_CLASSES),
        notes=notes or [],
    )


@router.get(
    "/{tenant_id}/plan",
    summary="Get the organization's plan",
    description=(
        "The organization's plan: its tier, its own seat budget, largest size class and most seats per package "
        "(0 or empty for its tier's), the plan as it applies, its admin's seat budget limit, what its seats that "
        "always run hold, and every tier's values. Requires the platform role."
    ),
    response_model=TenantPlanResponse,
    response_model_exclude_none=True,
    responses={
        200: {"description": "The plan"},
        403: {"description": "The platform role required"},
        404: {"description": "The tenant has no compute domain"},
    },
)
async def get_tenant_plan(
    tenant_id: str,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantPlanResponse:
    """Read the organization's plan for the operator's plan editor."""
    from ....core.tenancy.tenant_domains import TenantDomainValidationError

    require_platform_admin(principal, detail="An organization's plan is the operator's")
    try:
        record = await asyncio.to_thread(_domain_registry().get_domain, tenant_id)
    except TenantDomainValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant '{tenant_id}' has no provisioned compute domain",
        )
    return await asyncio.to_thread(_plan_response, record)


@router.patch(
    "/{tenant_id}/plan",
    summary="Change the organization's plan",
    description=(
        "Change the organization's tier, seat budget, largest size class, most seats per package (0 or empty "
        "for its tier's) or schedule caps (0 for the platform's, 50 per person and 2,000 per organization). A field left out keeps its value, and nothing else on the compute domain moves. A seat "
        "budget lowered below what the organization's seats that always run hold is refused; an admin's limit "
        "above the new seat budget is cleared and the answer says so. Seats and settings already running keep "
        "running; the next start or settings change is held to the new plan. Requires the platform role."
    ),
    response_model=TenantPlanResponse,
    response_model_exclude_none=True,
    responses={
        200: {"description": "The plan after the change"},
        400: {"description": "Nothing to change, an invalid value, below the seats that always run, or no compute domain"},
        403: {"description": "The platform role required"},
    },
)
async def change_tenant_plan(
    tenant_id: str,
    body: TenantPlanRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantPlanResponse:
    """Change only the organization's plan fields, as the operator."""
    from ....core.bundles.seat_settings import plan_tiers, tier_plan
    from ....core.tenancy.tenant_domains import TenantDomainValidationError

    require_platform_admin(principal, detail="An organization's plan is the operator's")
    note_platform_action(principal, tenant_id)
    wanted = {key: value for key, value in body.model_dump().items() if value is not None}
    try:
        change = await asyncio.to_thread(_domain_registry().set_plan, tenant_id, **wanted)
    except TenantDomainValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    record = change.record
    notes: List[str] = []
    if change.limit_cleared_gib:
        notes.append(
            f"The organization admin's seat budget limit of {change.limit_cleared_gib} GiB was above the new plan "
            "and was cleared; its seats have the plan's budget."
        )
    for name, limit in change.schedule_limits_cleared.items():
        notes.append(f"The organization admin's limit of {limit} ({name.replace('_', ' ')}) was above the new plan and "
                     "was cleared; the plan's cap applies.")
    if "tier" in wanted and record.tier not in plan_tiers():
        unnamed = tier_plan(record.tier)
        notes.append(
            f"No plan setting names the tier '{record.tier}'; where the organization has no value of its own it "
            f"gets the platform's ({unnamed['seat_budget_gib']} GiB, {unnamed['max_size_class']}, "
            f"{unnamed['max_package_seats']} seats per package)."
        )
    logger.info(
        "admin_audit",
        action="tenant_plan_changed",
        tenant_id=record.tenant_id,
        principal_id=principal.id,
        changes=wanted,
        limit_cleared_gib=change.limit_cleared_gib,
    )
    return await asyncio.to_thread(_plan_response, record, notes)


@router.put(
    "/{tenant_id}/workspace-retire-max",
    summary="Limit how long people's own workspaces are kept unused",
    description=(
        "Set the most days a person's own workspace is kept unused before it is deleted, files included, at most the "
        "platform's (0 for the platform's). Each owner picks their workspace's days up to it; a workspace set longer "
        "keeps its setting until its owner changes it. The organization's tenant admin or a platform admin."
    ),
    response_model=TenantDomainResponse,
    response_model_exclude_none=True,
    responses={
        200: {"description": "The domain with its new maximum"},
        400: {"description": "Above the platform's, or the tenant has no compute domain"},
        403: {"description": "The tenant's admin or the platform role required"},
    },
)
async def set_workspace_retire_max(
    tenant_id: str,
    body: WorkspaceRetireMaxRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantDomainResponse:
    """Set (or restore to the platform's) the organization's most days a person's own workspace is kept unused."""
    import asyncio

    from ....core.tenancy.tenant_domains import TenantDomainValidationError

    _require_project_admin(principal, tenant_id)
    try:
        record = await asyncio.to_thread(_domain_registry().set_workspace_retire_max, tenant_id, body.max_days)
    except TenantDomainValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _domain_response(record)


AUDIT_RETENTION_SET = "api.audit_retention_set"


@router.put(
    "/{tenant_id}/audit-retention",
    summary="Set how long the organization's audit rows are kept",
    description=(
        "Set the days the organization's audit rows are kept: between 30 and the platform's maximum (730 by "
        "default), or 0 for the platform's default (365). Rows older than it are deleted by the next retention pass, "
        "within 6 hours, and cannot be brought back. The organization's tenant admin or a platform admin. Writes an "
        "Audit row (api.audit_retention_set: the old and new days) before the change; if it cannot be written "
        "nothing changes."
    ),
    response_model=TenantDomainResponse,
    response_model_exclude_none=True,
    responses={
        200: {"description": "The domain with its new retention"},
        400: {"description": "Outside the platform's bounds, or the tenant has no compute domain"},
        403: {"description": "The tenant's admin or the platform role required"},
        503: {"description": "The Audit row could not be written; nothing changed"},
    },
)
async def set_audit_retention(
    tenant_id: str,
    body: AuditRetentionRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantDomainResponse:
    """Set (or restore to the platform's) how long the organization's audit rows are kept, its Audit row first."""
    import asyncio
    import uuid
    from datetime import datetime, timezone

    from ....core.audit.events import record_api_action
    from ....core.tenancy.tenant_domains import (
        MIN_AUDIT_RETENTION_DAYS,
        TenantDomainValidationError,
        max_audit_retention_days,
    )

    _require_project_admin(principal, tenant_id)
    ceiling = max_audit_retention_days()
    if body.days and not MIN_AUDIT_RETENTION_DAYS <= body.days <= ceiling:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Audit rows are kept between {MIN_AUDIT_RETENTION_DAYS} and {ceiling} days, "
                                   "or 0 for the platform's")
    registry = _domain_registry()
    existing = await asyncio.to_thread(registry.get_domain, tenant_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Tenant '{tenant_id}' has no provisioned compute domain")
    try:
        await asyncio.to_thread(record_api_action, {
            "command_id": str(uuid.uuid4()), "command_type": AUDIT_RETENTION_SET, "tenant_id": tenant_id,
            "principal_id": principal.id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "detail": f"{existing.audit_retention_days or 'platform default'} -> {body.days or 'platform default'} days",
        }, strict=True)
    except Exception as exc:
        logger.error("audit_retention_setting_unrecorded", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The Audit record cannot be written; nothing changed")
    try:
        record = await asyncio.to_thread(registry.set_audit_retention, tenant_id, body.days)
    except TenantDomainValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _domain_response(record)


KEEP_AWAKE_SET = "api.keep_awake_set"


@router.put(
    "/{tenant_id}/keep-awake",
    summary="Set whether people may keep a workspace running",
    description=(
        "Choose whether the organization's people may keep a chat's workspace running while the rest of the "
        "organization sleeps (on by default), and for at most how many hours (0 for the default, 8; at most 24). "
        "Turning it off does not stop the workspaces kept running now; their admin can stop each. The "
        "organization's tenant admin or a platform admin. Writes an Audit row (api.keep_awake_set) before the "
        "change; if it cannot be written nothing changes."
    ),
    response_model=TenantDomainResponse,
    response_model_exclude_none=True,
    responses={
        200: {"description": "The domain with its new setting"},
        400: {"description": "More than 24 hours, or the tenant has no compute domain"},
        403: {"description": "The tenant's admin or the platform role required"},
        503: {"description": "The Audit row could not be written; nothing changed"},
    },
)
async def set_keep_awake(
    tenant_id: str,
    body: KeepAwakeSettingRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantDomainResponse:
    """Set the organization's keep-awake: on or off, and its cap in hours."""
    import asyncio
    import uuid
    from datetime import datetime, timezone

    from ....core.audit.events import record_api_action
    from ....core.tenancy.tenant_domains import TenantDomainValidationError

    _require_project_admin(principal, tenant_id)
    cap = f"{body.cap_hours} hours" if body.cap_hours else "the default"
    try:
        await asyncio.to_thread(record_api_action, {
            "command_id": str(uuid.uuid4()), "command_type": KEEP_AWAKE_SET, "tenant_id": tenant_id,
            "principal_id": principal.id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "detail": f"{'on' if body.enabled else 'off'}, at most {cap}",
        }, strict=True)
    except Exception as exc:
        logger.error("keep_awake_setting_unrecorded", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The Audit record cannot be written; nothing changed")
    try:
        record = await asyncio.to_thread(_domain_registry().set_keep_awake, tenant_id, enabled=body.enabled,
                                         cap_hours=body.cap_hours)
    except TenantDomainValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _domain_response(record)


ADMIN_DATA_ACCESS_SET = "api.admin_data_access_set"


def _record_setting_change(principal: Principal, tenant_id: str, old: str, new: str, reason: str) -> None:
    """The setting change's Audit row; raises when it cannot be written, so nothing changes."""
    import uuid
    from datetime import datetime, timezone

    from ....core.audit.events import record_api_action

    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": ADMIN_DATA_ACCESS_SET, "tenant_id": tenant_id,
        "principal_id": principal.id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "detail": f"{old} -> {new}: {reason}",
    }, strict=True)


@router.put(
    "/{tenant_id}/admin-data-access",
    summary="Set the organization's admin data access",
    description=(
        "Choose whether the organization's admins (platform staff included) may read members' private files, "
        "memories and conversations inside a case or with a reason (with_reason, the default) or not at all "
        "(off). The organization's tenant admin or a platform admin. Writes an Audit row "
        "(api.admin_data_access_set: the old and new value and the reason) before the change; if it cannot "
        "be written nothing changes."
    ),
    response_model=TenantResponse,
    responses={
        200: {"description": "The tenant with its new setting"},
        403: {"description": "The tenant's admin or the platform role required"},
        404: {"description": "Not found"},
        503: {"description": "The Audit row could not be written; nothing changed"},
    },
)
async def set_admin_data_access(
    tenant_id: str,
    body: AdminDataAccessRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantResponse:
    """Change the organization's admin data access, its Audit row first."""
    import asyncio

    _require_project_admin(principal, tenant_id)
    registry = _registry()
    try:
        current = registry.get_tenant(tenant_id)
    except (TenantNotFoundError, TenantValidationError) as exc:
        raise _http_from_registry(exc) from exc
    wanted = parse_admin_data_access(body.admin_data_access)
    if wanted is current.admin_data_access:
        return _tenant_response(current)
    try:
        await asyncio.to_thread(_record_setting_change, principal, current.id, current.admin_data_access.value,
                                wanted.value, " ".join(body.reason.split()))
    except Exception as exc:
        logger.error("admin_data_access_unrecorded", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The Audit record cannot be written; nothing changed")
    record = registry.set_admin_data_access(current.id, wanted)
    from ....core.oversight.action_record import setting_changed

    # The action record keeps content only under with_reason: the seats read the setting from its projection.
    await asyncio.to_thread(setting_changed, current.id)
    return _tenant_response(record)


def _delete_in_progress(tenant_id: str) -> str:
    """The tenant id when a delete of it stopped part way (its marker is set), else ``""``."""
    from ....core.distributed.redis_manager import get_sync_redis_client
    from ....core.distributed.tenant_keys import normalize_tenant_id
    from ....core.tenancy.tenant_purge import deleting_key

    tid = normalize_tenant_id(tenant_id)
    return tid if tid and get_sync_redis_client("tenant_api").exists(deleting_key(tid)) else ""


@router.delete(
    "/{tenant_id}",
    summary="Delete tenant",
    description=(
        "Delete a disabled tenant everywhere: its seats and snapshots, catalog and vault rows (its encryption key "
        "among them) and Valkey keys. Its audit record and spend history stay until their retention. Refused "
        "with 409 unless the tenant is disabled and no other tenant runs a bundle it published. A delete that "
        "reported errors can be run again to finish, after its catalog rows are gone. Requires admin."
    ),
    response_model=TenantDeleteResponse,
    responses={
        200: {"description": "Deleted; the report lists what was removed"},
        403: {"description": "Admin required"},
        404: {"description": "Not found"},
        409: {"description": "Not disabled, or other tenants run bundles it published"},
    },
)
async def delete_tenant(
    tenant_id: str,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantDeleteResponse:
    """Delete a disabled tenant; the platform worker runs ``core.delete_tenant``."""
    _require_admin(principal)
    from ....core.tenancy.tenant_purge import catalog_inventory
    from ..shared.lifecycle_dispatch import run_lifecycle_command

    try:
        record = _registry().get_tenant(tenant_id)
    except TenantNotFoundError as exc:
        # A delete that stopped part way after its catalog rows went is finished by running it again.
        target = await asyncio.to_thread(_delete_in_progress, tenant_id)
        if not target:
            raise _http_from_registry(exc) from exc
    except TenantValidationError as exc:
        raise _http_from_registry(exc) from exc
    else:
        from ....core.tenancy.tenant_registry import STACK_TENANT_IDS

        if record.id in STACK_TENANT_IDS:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail=f"The {record.id} tenant cannot be deleted")
        if record.status != "disabled":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail=f"Tenant {record.id} is {record.status}; disable it first")
        elsewhere = catalog_inventory(record.id)["installs_elsewhere"]
        if elsewhere:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Other tenants run bundles {record.id} published; withdraw or uninstall them first: "
                       + ", ".join(elsewhere),
            )
        target = record.id
    report = await run_lifecycle_command(
        "core.delete_tenant", {"tenant_id": target}, principal, timeout_seconds=600, action="tenant_delete",
    )
    return TenantDeleteResponse.model_validate(report)


class TenantKeyRotateRequest(BaseModel):
    """Rotate an organization's encryption key."""

    emergency: bool = Field(
        default=False,
        description=("Also move the organization's search and workspace authority to the new key. Every seat of the "
                     "organization is released and its search is re-keyed before any seat starts again: an outage "
                     "of that organization, seconds for a small one, minutes for a large one. For an organization "
                     "whose last emergency rotation did not finish its re-key, no key is made: the re-key is "
                     "finished."),
        json_schema_extra={"example": False},
    )
    reason: str = Field(..., min_length=1, max_length=300,
                        description="Why the key is rotated (a yearly rotation, a change of who has production "
                                    "access, the customer's request, a suspected leak); kept on the organization's "
                                    "Audit row for the rotation, with who asked and when.",
                        json_schema_extra={"example": "yearly"})
    timeout_seconds: int = Field(default=1800, ge=30, le=3600,
                                 description="Seconds to wait for the platform worker's answer.",
                                 json_schema_extra={"example": 1800})


class TenantKeyRotateResponse(BaseModel):
    """What one rotation of an organization's key did."""

    tenant_id: str = Field(..., description="The organization.", json_schema_extra={"example": "acme"})
    emergency: bool = Field(..., description="Whether search and workspaces moved to the new key.",
                            json_schema_extra={"example": False})
    previous_version: int = Field(..., description="The key version replaced; it stays readable.",
                                  json_schema_extra={"example": 1})
    version: int = Field(..., description="The new key's version.", json_schema_extra={"example": 2})
    derivation_version: int = Field(..., description="The key version search and workspace authorities derive from.",
                                    json_schema_extra={"example": 1})
    seconds: float = Field(..., description="How long the rotation took.", json_schema_extra={"example": 0.4})
    released: Optional[Dict[str, Any]] = Field(default=None, description="Emergency: the release of the "
                                                                         "organization's seats.")
    resumed: bool = Field(default=False, description="Emergency: no key was made; this run finished the re-key an "
                                                     "earlier emergency rotation left unfinished.",
                          json_schema_extra={"example": False})
    rekey_ran: List[str] = Field(default_factory=list, description="Emergency: the pending steps the catch-up ran.")
    rekey_left: List[str] = Field(default_factory=list, description="Emergency: the pending steps still recorded.")
    rekey_unfinished: Optional[str] = Field(
        default=None,
        description="Emergency: why the re-key step is not finished (it failed, or the organization's wake is "
                    "running it). An organization that sleeps runs it again at its next wake, before any seat "
                    "starts; for any organization, an emergency rotation run again finishes it.")
    rekey_failed: bool = Field(default=False, description="Emergency: the re-key step failed here.",
                               json_schema_extra={"example": False})


TENANT_KEY_ROTATE = "api.tenant_key_rotate"


@router.post(
    "/{tenant_id}/key/rotate",
    summary="Rotate an organization's key",
    description=(
        "Make a new encryption key for the organization. New records are wrapped under it from each process's "
        "next read of the key (at once on the API and platform workers, within an hour on a seat); the replaced "
        "key is kept, so every stored record stays readable. With `emergency` the organization's search and "
        "workspace authority move to the new key too: its seats are released and its search is re-keyed before "
        "any seat starts again. An emergency rotation of an organization whose last one did not finish its "
        "re-key makes no key and finishes that re-key. Writes an Audit row on the organization's record "
        "(api.tenant_key_rotate: routine or emergency, and the reason) before it rotates; if the row cannot be "
        "written nothing rotates. Requires the platform role."
    ),
    response_model=TenantKeyRotateResponse,
    responses={
        200: {"description": "Rotated; the report says which versions"},
        403: {"description": "The platform role required"},
        404: {"description": "Not found"},
        408: {"description": "The rotation did not answer within timeout_seconds"},
        409: {"description": "Refused, nothing rotated: another rotation runs; a routine rotation while an "
                             "emergency rotation's re-key is unfinished; an emergency rotation while a seat of "
                             "the organization does not release or a catch-up of its stored data is running"},
        503: {"description": "The Audit row could not be written; nothing rotated"},
    },
)
async def rotate_tenant_key_endpoint(
    tenant_id: str,
    request: TenantKeyRotateRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantKeyRotateResponse:
    """Rotate the organization's key; the platform worker runs ``core.rotate_tenant_key``."""
    require_platform_admin(principal, detail="Rotating an organization's key needs the platform role")
    from ..shared.lifecycle_dispatch import run_lifecycle_command

    try:
        record = _registry().get_tenant(tenant_id)
    except (TenantNotFoundError, TenantValidationError) as exc:
        raise _http_from_registry(exc) from exc
    note_platform_action(principal, record.id)
    import asyncio
    import uuid
    from datetime import datetime, timezone

    from ....core.audit.events import record_api_action

    kind = "emergency" if request.emergency else "routine"
    try:
        await asyncio.to_thread(record_api_action, {
            "command_id": str(uuid.uuid4()), "command_type": TENANT_KEY_ROTATE, "tenant_id": record.id,
            "principal_id": principal.id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "detail": f"{kind}: {request.reason}",
        }, strict=True)
    except Exception as exc:
        logger.error("tenant_key_rotation_unrecorded", tenant_id=record.id, error=str(exc),
                     error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The Audit record cannot be written; nothing rotated")
    report = await run_lifecycle_command(
        "core.rotate_tenant_key",
        {"tenant_id": record.id, "emergency": request.emergency, "reason": request.reason},
        principal, timeout_seconds=request.timeout_seconds, action="tenant_key_rotate",
    )
    if (report or {}).get("status") == "refused":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=report.get("reason") or "refused")
    return TenantKeyRotateResponse.model_validate({k: v for k, v in report.items() if k != "status"})


@router.get(
    "/{tenant_id}/projects",
    summary="List projects for a tenant",
    description="List the projects inside a tenant.",
    response_model=ProjectListResponse,
    responses={
        200: {"description": "Project list"},
        403: {"description": "Not authorized"},
        404: {"description": "Tenant not found"},
    },
)
async def list_projects(
    tenant_id: str,
    status_filter: Optional[str] = Query(
        None,
        alias="status",
        description="Filter by status (active or disabled)",
    ),
    principal: Principal = Depends(get_authenticated_principal),
) -> ProjectListResponse:
    """List projects for one tenant."""
    _assert_tenant_readable(principal, tenant_id)
    try:
        records = _registry().list_projects(tenant_id, status=status_filter)
    except (TenantNotFoundError, TenantValidationError) as exc:
        raise _http_from_registry(exc) from exc
    return ProjectListResponse(projects=[_project_response(r) for r in records])


@router.post(
    "/{tenant_id}/projects",
    summary="Create project",
    description="Create a project inside a tenant. Requires the tenant's admin or the platform role.",
    response_model=ProjectResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Project created"},
        400: {"description": "Invalid payload"},
        403: {"description": "The tenant's admin or the platform role required"},
        404: {"description": "Tenant not found"},
        409: {"description": "Project already exists"},
    },
)
async def create_project(
    tenant_id: str,
    body: ProjectCreateRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> ProjectResponse:
    """Create a project inside a tenant."""
    _require_project_admin(principal, tenant_id)
    try:
        record = _registry().create_project(
            tenant_id=tenant_id,
            project_id=body.id,
            name=body.name,
            description=body.description,
            status=body.status,
            file_sharing=ProjectSharing(body.file_sharing),
            workflow_sharing=ProjectSharing(body.workflow_sharing),
            agent_accounts=body.agent_accounts,
        )
    except (
        TenantNotFoundError,
        ProjectConflictError,
        TenantValidationError,
    ) as exc:
        raise _http_from_registry(exc) from exc
    forget_project_status(record.tenant_id, record.id)
    return _project_response(record)


@router.get(
    "/{tenant_id}/projects/{project_id}",
    summary="Get project",
    description="Get one project inside a tenant.",
    response_model=ProjectResponse,
    responses={
        200: {"description": "Project"},
        403: {"description": "Not authorized"},
        404: {"description": "Not found"},
    },
)
async def get_project(
    tenant_id: str,
    project_id: str,
    principal: Principal = Depends(get_authenticated_principal),
) -> ProjectResponse:
    """Get one project from the catalog."""
    _assert_tenant_readable(principal, tenant_id)
    try:
        record = _registry().get_project(tenant_id, project_id)
    except (TenantNotFoundError, ProjectNotFoundError, TenantValidationError) as exc:
        raise _http_from_registry(exc) from exc
    return _project_response(record)


@router.patch(
    "/{tenant_id}/projects/{project_id}",
    summary="Update project",
    description=(
        "Update a project's display fields or status. A disabled project refuses requests that name it; "
        "the default project cannot be disabled. Requires the tenant's admin or the platform role."
    ),
    response_model=ProjectResponse,
    responses={
        200: {"description": "Project updated"},
        400: {"description": "Invalid payload, or disabling the default project"},
        403: {"description": "The tenant's admin or the platform role required"},
        404: {"description": "Not found"},
    },
)
async def update_project(
    tenant_id: str,
    project_id: str,
    body: ProjectUpdateRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> ProjectResponse:
    """Update a project catalog entry."""
    _require_project_admin(principal, tenant_id)
    try:
        record = _registry().update_project(
            tenant_id,
            project_id,
            name=body.name,
            description=body.description,
            status=body.status,
            file_sharing=ProjectSharing(body.file_sharing) if body.file_sharing else None,
            workflow_sharing=ProjectSharing(body.workflow_sharing) if body.workflow_sharing else None,
            agent_accounts=body.agent_accounts,
        )
    except (TenantNotFoundError, ProjectNotFoundError, TenantValidationError) as exc:
        raise _http_from_registry(exc) from exc
    forget_project_status(record.tenant_id, record.id)
    return _project_response(record)


PROJECT_DELETE = "api.project_delete"


class ProjectDeleteResponse(BaseModel):
    """What a project delete removed; ``deleted`` is false while a step is left to finish."""

    tenant_id: str = Field(..., description="The project's organization", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="The project", json_schema_extra={"example": "research"})
    deleted: bool = Field(..., description="Every step succeeded and the project is gone; false: run the delete "
                                           "again to finish the steps in errors (the project stays, disabled)")
    errors: List[str] = Field(default_factory=list, description="Steps that failed; running the delete again "
                                                                "finishes them")
    steps: Dict[str, Any] = Field(default_factory=dict, description="What each step removed, by step: catalog rows, "
                                  "conversations and their workspaces, memory vectors, files, keys, vault rows, "
                                  "records")


def _record_project_delete(principal: Principal, tenant_id: str, project_id: str) -> None:
    """The delete's Audit row, written strictly before anything is deleted."""
    import uuid
    from datetime import datetime, timezone

    from ....core.audit.events import record_api_action

    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": PROJECT_DELETE, "tenant_id": tenant_id,
        "project_id": project_id, "principal_id": principal.id,
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "item_ref": f"project:{project_id}", "detail": "delete and purge",
    }, strict=True)


@router.delete(
    "/{tenant_id}/projects/{project_id}",
    summary="Delete project and everything it holds",
    description=(
        "Delete a disabled project and purge what it holds: its memory, conversations and their workspaces, files, "
        "MCP sign-in tokens and Lockbox entries, checkpoints, bundle state, schedules, service accounts and "
        "settings, then its catalog row. It cannot be undone. A step that fails is reported (deleted false) and the "
        "project stays, disabled, for the delete to be run again; the audit record and spend history keep its rows "
        "until their retention. The default project cannot be deleted. The organization's tenant admin or a "
        "platform admin; an Audit row (api.project_delete) is written first."
    ),
    response_model=ProjectDeleteResponse,
    responses={
        200: {"description": "What was deleted; deleted false names the steps left"},
        400: {"description": "The default project cannot be deleted"},
        403: {"description": "The tenant's admin or the platform role required"},
        404: {"description": "Not found"},
        409: {"description": "The project is not disabled"},
        503: {"description": "The Audit row could not be written; nothing was deleted"},
    },
)
async def delete_project(
    tenant_id: str,
    project_id: str,
    principal: Principal = Depends(get_authenticated_principal),
) -> ProjectDeleteResponse:
    """Purge a disabled project on the platform worker (``core.delete_project``), its Audit row first."""
    from ..shared.lifecycle_dispatch import run_lifecycle_command

    _require_project_admin(principal, tenant_id)
    try:
        record = _registry().get_project(tenant_id, project_id)
    except (TenantNotFoundError, ProjectNotFoundError, TenantValidationError) as exc:
        raise _http_from_registry(exc) from exc
    if record.id == "default":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The default project cannot be deleted")
    if (record.status or "active") != "disabled":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"Project {record.id} is {record.status or 'active'}; disable it first")
    try:
        await asyncio.to_thread(_record_project_delete, principal, tenant_id, record.id)
    except Exception as exc:
        logger.error("project_delete_unrecorded", tenant_id=tenant_id, project_id=record.id, error=str(exc),
                     error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The Audit record cannot be written; nothing was deleted")
    # A platform-only command. ``_require_project_admin`` above has checked the caller against this
    # organization, so its own admin's delete runs as the platform too, naming the admin as who asked.
    report = await run_lifecycle_command(
        "core.delete_project", {"tenant_id": tenant_id, "project_id": record.id}, principal,
        timeout_seconds=600, action="project_delete", as_platform=True,
    )
    forget_project_status(tenant_id, record.id)
    steps = {k: v for k, v in dict(report).items()
             if k not in ("tenant_id", "project_id", "deleted", "errors", "requested_by")}
    return ProjectDeleteResponse(tenant_id=tenant_id, project_id=record.id, deleted=bool(report.get("deleted")),
                                 errors=list(report.get("errors") or []), steps=steps)


@router.put(
    "/{tenant_id}/provider-policy",
    response_model=PolicyResponse,
    summary="Set a tenant's provider policy",
    responses={
        200: {"description": "The tenant's policy after the change"},
        400: {"description": "Unknown provider"},
        401: {"description": "Missing or invalid token"},
        403: {"description": "Not an admin; another tenant named by a tenant's admin; or platform terms set by a "
                             "tenant's admin"},
    },
)
async def set_tenant_provider_policy(
    tenant_id: str,
    body: PolicyDocument,
    principal: Principal = Depends(get_authenticated_principal),
) -> PolicyResponse:
    """Set a tenant's override of the platform's provider terms (platform admins), or its own "own key only"
    providers (the tenant's admins: ``own_keys_only`` alone)."""
    import asyncio

    from .providers import set_tenant_policy

    return await asyncio.to_thread(set_tenant_policy, principal, tenant_id, body)


@router.delete(
    "/{tenant_id}/provider-policy",
    response_model=PolicyResponse,
    summary="Clear a tenant's provider policy",
    responses={
        200: {"description": "The tenant's policy after the change (the default's terms, its own choices kept)"},
        401: {"description": "Missing or invalid token"},
        403: {"description": "Not a platform admin"},
    },
)
async def clear_tenant_provider_policy(
    tenant_id: str,
    principal: Principal = Depends(get_authenticated_principal),
) -> PolicyResponse:
    """Drop a tenant's override of the platform's provider terms so it inherits the default again."""
    import asyncio

    from .providers import clear_tenant_policy

    return await asyncio.to_thread(clear_tenant_policy, principal, tenant_id)
