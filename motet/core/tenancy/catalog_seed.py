"""
Motet - Catalog seed: the tenants a stack starts with

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Writes a seeded tenant's catalog rows (``catalog.tenants`` and its
    ``default`` project in ``catalog.projects``) when they are missing, and
    leaves existing rows as they are. Every stack has two tenants, each with
    its ``default`` project: ``platform``, where the platform's own
    principals act (no people), and ``operator``, the organization staff
    sign in to and where the API key acts. A request's project must be
    active in its tenant's catalog. The migrator seeds both after every
    migration run, so a fresh or wiped stack has them before the API starts.
    The sample tenant ``acme`` is a local seed only
    (``TenantRegistry.ensure_defaults``), never written by the migrator.
    ``seed_name`` gives a seeded tenant's display name to any other path
    that creates its row first (local compose's domain seed), so ``acme``
    is ``Acme`` whichever writes it.

Dependencies:
    - motet.core.tenancy.tenant_catalog_record: the record the rows go to
    - motet.core.distributed.tenant_keys: ``PLATFORM_TENANT_ID``, ``OPERATOR_TENANT_ID``
    - structlog: one log line when a row is created

Usage:
    from motet.core.tenancy.catalog_seed import STACK_SEEDS, seed_name, seed_tenant
    for seed in STACK_SEEDS:
        tenant_created, project_created = seed_tenant(record, seed)
    seed_name("acme")   # "Acme"; "" for a tenant no stack seeds

Notes:
    - Rows only: no Valkey projection and no tenant key. The caller that
      holds Valkey (``TenantRegistry.ensure_defaults``) projects a tenant it
      created; otherwise the platform worker's catalog reconcile
      (``imf.catalog.project``) projects it. The tenant's encryption key is
      minted on first use by a process that holds the vault master key.
    - Each row is an ``INSERT ... ON CONFLICT DO NOTHING``; a run that finds
      both rows writes nothing and does not move the tenant's revision.
    - Light imports only: the migrator image runs it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple

import structlog

from motet.core.distributed.tenant_keys import OPERATOR_TENANT_ID, PLATFORM_TENANT_ID
from motet.core.tenancy.admin_data_access import DEFAULT_ADMIN_DATA_ACCESS
from motet.core.tenancy.tenant_catalog_record import TenantCatalogRecord
from motet.core.utils.timestamps import utcnow_iso

logger = structlog.get_logger(__name__)

# The project a request runs in when it names none; every tenant has it.
DEFAULT_PROJECT_ID = "default"


@dataclass(frozen=True)
class SeedTenant:
    """A tenant a stack starts with: its id, display name and description."""

    id: str
    name: str
    description: str


#: The platform's own tenant, on every stack (the migrator seeds it).
PLATFORM_SEED = SeedTenant(PLATFORM_TENANT_ID, "Motet Platform", "The platform's own state and system work; no people")

#: The staff's organization, on every stack (the migrator seeds it).
OPERATOR_SEED = SeedTenant(OPERATOR_TENANT_ID, "Motet Operator", "The organization platform staff sign in to")

#: The tenants every stack has.
STACK_SEEDS = (PLATFORM_SEED, OPERATOR_SEED)

#: The Keycloak sample organization (``acme-user``), local stacks only.
SAMPLE_SEED = SeedTenant("acme", "Acme", "Sample Keycloak organization used by acme-user")


def seed_name(tenant_id: str) -> str:
    """The display name a stack seeds ``tenant_id`` with (``Acme`` for ``acme``), or "" for any other tenant."""
    for seed in (*STACK_SEEDS, SAMPLE_SEED):
        if seed.id == tenant_id:
            return seed.name
    return ""


def create_default_project(record: TenantCatalogRecord, tenant_id: str) -> bool:
    """Write ``tenant_id``'s ``default`` project unless it exists; True when created."""
    now = utcnow_iso()
    created = record.create_project({
        "tenant_id": tenant_id, "id": DEFAULT_PROJECT_ID, "name": "Default", "status": "active",
        "description": "", "created_at": now, "updated_at": now,
    })
    if created:
        logger.info("project_catalog_created", tenant_id=tenant_id, project_id=DEFAULT_PROJECT_ID)
    return created


def seed_tenant(record: TenantCatalogRecord, seed: SeedTenant) -> Tuple[bool, bool]:
    """Write ``seed``'s tenant row and its ``default`` project when missing; (tenant created, project created)."""
    now = utcnow_iso()
    tenant_created = record.create_tenant({
        "id": seed.id, "name": seed.name, "status": "active", "description": seed.description,
        "created_at": now, "updated_at": now, "admin_data_access": DEFAULT_ADMIN_DATA_ACCESS.value,
    })
    if tenant_created:
        logger.info("tenant_catalog_seeded", tenant_id=seed.id)
    return tenant_created, create_default_project(record, seed.id)


__all__ = [
    "DEFAULT_PROJECT_ID",
    "OPERATOR_SEED",
    "PLATFORM_SEED",
    "STACK_SEEDS",
    "SAMPLE_SEED",
    "SeedTenant",
    "create_default_project",
    "seed_name",
    "seed_tenant",
]
