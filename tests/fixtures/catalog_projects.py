"""
Motet - Catalog projects for integration tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    An API request works in a project that must be active in its tenant's
    catalog (``catalog.projects``); a tenant without a catalog row gets 404
    ``project_not_found``. Integration tests that act inside a project put
    their tenant and project in the real catalog first, the way
    provisioning does: ``TenantRegistry.create_tenant`` (the tenant row, its
    ``default`` project and its encryption key), then
    ``TenantRegistry.create_project`` for any other project.

    ``provision_catalog_project`` does that idempotently.
    ``create_catalogued_service_account`` provisions the account's tenant
    and project, then creates the service account, so a token minted
    straight from ``ServiceAccountManager`` works in a project the API
    accepts. The ``catalog_test_tenants`` fixture provisions the tenants
    tests authenticate as without a service account: ``operator`` (the
    configured API key), ``platform`` (the platform's own system work) and
    ``test-tenant`` (dev principal headers, and the tenant the Docker test
    stack's ``worker-1`` / ``worker-2`` serve: ``LIVE_WORKER_TENANT``).

Dependencies:
    - pytest: the ``catalog_test_tenants`` fixture
    - motet.core.tenancy.tenant_registry: the catalog writes provisioning uses
    - motet.interfaces.api.shared.projects: drops the API's cached project status
    - motet.core.security.service_accounts: ``ServiceAccountManager``

Usage:
    from tests.fixtures.catalog_projects import (
        create_catalogued_service_account, provision_catalog_project,
    )

    provision_catalog_project("test-tenant", "production")
    token = create_catalogued_service_account(
        sa_manager, name="ci", tenant_id="acme-x", project_id="production",
        roles=["user"], created_by="test@example.com",
    )

    @pytest.mark.usefixtures("catalog_test_tenants")
    def test_stats_with_the_api_key(): ...

Notes:
    - ``tests/integration/conftest.py`` exposes ``catalog_test_tenants``;
      ``tests/integration/api/conftest.py`` makes it autouse.
    - Needs the catalog database (the Docker test stack); unit tests use
      ``tests.fixtures.memory_catalog`` instead.
    - Rows stay after the test, as a provisioned tenant's would: fixed ids
      are reused on the next run, random ones stay in the test database.
"""

from __future__ import annotations

from typing import Any

import pytest

from motet.core.tenancy.tenant_registry import (
    DEFAULT_PROJECT_ID,
    ProjectConflictError,
    TenantConflictError,
    TenantRegistry,
)
from motet.interfaces.api.shared.projects import forget_project_status


# The tenant the Docker test stack's worker-1 / worker-2 serve
# (MOTET_WORKER_ASSIGNED_TENANT_ID): a live-worker test sends its commands as it.
LIVE_WORKER_TENANT = "test-tenant"


def provision_catalog_project(tenant_id: str, project_id: str = DEFAULT_PROJECT_ID) -> None:
    """Put ``tenant_id`` (with its ``default`` project) and ``project_id`` in the catalog, active; existing rows are kept."""
    registry = TenantRegistry()
    try:
        registry.create_tenant(tenant_id=tenant_id)
    except TenantConflictError:
        registry.ensure_default_project(tenant_id)
    if project_id != DEFAULT_PROJECT_ID:
        try:
            registry.create_project(tenant_id=tenant_id, project_id=project_id)
        except ProjectConflictError:
            pass
    forget_project_status(tenant_id, project_id)


#: The tenants tests authenticate as without a service account: the
#: configured API key (``operator``), the platform's own system work
#: (``platform``) and dev principal headers (``test-tenant``).
CATALOG_TEST_TENANTS = ("operator", "platform", "test-tenant")


def create_catalogued_service_account(manager: Any, **fields: Any) -> str:
    """``manager.create_service_account(**fields)`` after its tenant and project are in the catalog.

    The token's scope is ``api`` (every route) unless ``scope`` says otherwise: these tokens
    stand in for a caller of the whole API, while a real account is ``deploy`` by default.
    """
    provision_catalog_project(fields["tenant_id"], fields.get("project_id") or DEFAULT_PROJECT_ID)
    fields.setdefault("scope", "api")
    return manager.create_service_account(**fields)


@pytest.fixture
def catalog_test_tenants() -> None:
    """``CATALOG_TEST_TENANTS`` and their ``default`` project in the catalog for this test."""
    for tenant_id in CATALOG_TEST_TENANTS:
        provision_catalog_project(tenant_id)


__all__ = [
    "CATALOG_TEST_TENANTS",
    "catalog_test_tenants",
    "create_catalogued_service_account",
    "provision_catalog_project",
]
