"""
Motet - Tenancy Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
    Last Modified: 2026-11-15

Description:
    Tenant and project catalog primitives for the control plane.
    tenant_registry.py holds the catalog registry (Postgres rows, Valkey
    tenant index) used by the tenants API and manage-app scope selector;
    catalog_seed.py writes the tenants a stack starts with. tenant_domains.py holds the tenant
    compute-domain catalog (dedicated worker pools, per-tenant discovery
    catalog, worker slot sizing, tenant request
    budget) used by routing, provisioning, and the warm-pool claim flow.
    ``seed_product_domain`` writes the catalog row plus a ready domain
    (local compose uses it for ``acme``).

Dependencies:
    - motet.core.tenancy.tenant_registry: catalog CRUD
    - motet.core.tenancy.catalog_seed: the seeded tenants
    - motet.core.tenancy.tenant_domains: compute-domain records and cache

Usage:
    from motet.core.tenancy import TenantRegistry
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

Notes:
    - Distinct from JWT tenant remapping and ScopedRegistry grants
    - Domain ids are validated slugs; "platform", "unassigned", and
      "default" are reserved. The migrator seeds ``platform`` (with its
      ``default`` project) on every stack through ``catalog_seed``; ``acme``
      is a local seed only.
"""

from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

from .tenant_domains import seed_product_domain
from .tenant_registry import (
    ALL_TENANTS,
    ProjectConflictError,
    ProjectNotFoundError,
    ProjectRecord,
    TenantConflictError,
    TenantNotFoundError,
    TenantRecord,
    TenantRegistry,
    TenantRegistryError,
    TenantValidationError,
    validate_catalog_id,
)

__all__ = [
    "ALL_TENANTS",
    "ProjectConflictError",
    "ProjectNotFoundError",
    "ProjectRecord",
    "TenantConflictError",
    "TenantNotFoundError",
    "TenantRecord",
    "TenantRegistry",
    "TenantRegistryError",
    "TenantValidationError",
    "validate_catalog_id",
    "seed_product_domain",
    "PLATFORM_TENANT_ID",
]
