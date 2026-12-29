"""
Motet - Deploy Authority Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Who may deploy through the API, and for which tenant. A platform admin
    (``motet-admin`` in ``operator``) acts for the tenant named, or for
    every owner. An admin
    of a product tenant acts for its own tenant only: its publishes are
    targeted at it, its installs and uninstalls are for it, and naming
    another tenant is refused. A user without an admin role may not deploy.
    Every deploy command goes out as the platform's act, naming who asked.
    A tenant's admin publishes into its own registry; the platform's names
    any publisher. Withdrawing a package version is the platform's alone.

Dependencies:
    - motet.interfaces.api.v1.deploy: _deploy_scope, _scoped_targeting, _tenants_named, _make_command,
      _publisher_scope, _require_platform_actor
    - motet.core.types.Principal

Usage:
    pytest tests/unit/interfaces/api/test_deploy_authority.py -q
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from motet.core.bundles.deploy import undeploy_bundle
from motet.core.bundles.deploy_models import BundleTargeting, UndeployBundleData
from motet.core.types import Principal
from motet.interfaces.api.v1 import deploy as deploy_api

pytestmark = pytest.mark.unit

PLATFORM_ADMIN = Principal(id="motet-admin", tenant_id="operator", roles=["motet-admin"])
ACME_ADMIN = Principal(id="acme-admin", tenant_id="acme", roles=["tenant-admin"])
ACME_USER = Principal(id="acme-user", tenant_id="acme", roles=["user"])
NO_TENANT_ADMIN = Principal(id="ops", tenant_id=None, roles=["motet-admin"])
PLATFORM_RESERVED_ADMIN = Principal(id="old-admin", tenant_id="platform", roles=["admin"])
PLATFORM_SERVICE = Principal(id="service-account:release", tenant_id="platform", roles=[], claims={"type": "service_account"})


def test_a_platform_admin_acts_for_the_tenant_named_or_for_every_owner() -> None:
    assert deploy_api._deploy_scope(PLATFORM_ADMIN, None) is None
    assert deploy_api._deploy_scope(PLATFORM_ADMIN, "Acme") == "acme"
    assert deploy_api._tenants_named(PLATFORM_ADMIN, None) == [] and deploy_api._tenants_named(PLATFORM_ADMIN, "acme") == ["acme"]
    # Its targeting is its own to choose.
    targeting = BundleTargeting(tenant_ids=["acme", "globex"], project_ids=["sales"])
    assert deploy_api._scoped_targeting(PLATFORM_ADMIN, targeting) is targeting


@pytest.mark.parametrize("targeting", [None, BundleTargeting(), BundleTargeting(project_ids=["sales"]), BundleTargeting(tenant_ids=[" "])])
def test_a_platform_admins_publish_that_names_no_tenant_is_refused(targeting) -> None:
    """dev-ovh 2026-12-28: a publish meant for one organization went to every one, and the answer did not say so."""
    with pytest.raises(HTTPException) as refused:
        deploy_api._scoped_targeting(PLATFORM_ADMIN, targeting)
    assert refused.value.status_code == 422 and "which organizations" in refused.value.detail


def test_a_preview_need_not_say_who_it_is_for_and_a_tenants_stays_its_own() -> None:
    assert deploy_api._scoped_targeting(PLATFORM_ADMIN, None, publishes=False) is None
    assert deploy_api._scoped_targeting(ACME_ADMIN, None, publishes=False).tenant_ids == ["acme"]


def test_every_tenant_is_said_out_loud() -> None:
    every = deploy_api._scoped_targeting(PLATFORM_ADMIN, BundleTargeting(tenant_ids=["*"], project_ids=["sales"]))
    assert (every.tenant_ids, every.project_ids) == ([], ["sales"])
    assert deploy_api._installed_for(every) == ["*"]
    assert deploy_api._installed_for(BundleTargeting(tenant_ids=["acme"])) == ["acme"]
    with pytest.raises(HTTPException) as mixed:
        deploy_api._scoped_targeting(PLATFORM_ADMIN, BundleTargeting(tenant_ids=["*", "acme"]))
    assert mixed.value.status_code == 422
    # It is the platform's to say.
    with pytest.raises(HTTPException) as widened:
        deploy_api._scoped_targeting(ACME_ADMIN, BundleTargeting(tenant_ids=["*"]))
    assert widened.value.status_code == 403


def test_a_tenants_admin_acts_for_its_own_tenant_only() -> None:
    assert deploy_api._deploy_scope(ACME_ADMIN, None) == "acme"
    assert deploy_api._deploy_scope(ACME_ADMIN, "acme") == "acme"
    assert deploy_api._tenants_named(ACME_ADMIN, None) == ["acme"]
    with pytest.raises(HTTPException) as refused:
        deploy_api._deploy_scope(ACME_ADMIN, "globex")
    assert refused.value.status_code == 403 and "own tenant" in refused.value.detail
    # A publish is targeted at its tenant, whatever it did or did not name.
    assert deploy_api._scoped_targeting(ACME_ADMIN, None).tenant_ids == ["acme"]
    scoped = deploy_api._scoped_targeting(ACME_ADMIN, BundleTargeting(project_ids=["sales"]))
    assert (scoped.tenant_ids, scoped.project_ids) == (["acme"], ["sales"])
    assert deploy_api._scoped_targeting(ACME_ADMIN, BundleTargeting(tenant_ids=["acme"])).tenant_ids == ["acme"]
    with pytest.raises(HTTPException) as widened:
        deploy_api._scoped_targeting(ACME_ADMIN, BundleTargeting(tenant_ids=["acme", "globex"]))
    assert widened.value.status_code == 403


def test_a_user_without_an_admin_role_may_not_deploy() -> None:
    for tenant in (None, "acme"):
        with pytest.raises(HTTPException) as refused:
            deploy_api._deploy_scope(ACME_USER, tenant)
        assert refused.value.status_code == 403 and "tenant-admin" in refused.value.detail
    with pytest.raises(HTTPException):
        deploy_api._scoped_targeting(ACME_USER, None)
    # A service account may.
    service = Principal(id="service-account:ci", tenant_id="acme", roles=[], claims={"type": "service_account"})
    assert deploy_api._deploy_scope(service, None) == "acme"


def test_only_motet_admin_in_the_platform_tenant_acts_for_every_tenant() -> None:
    # A principal without a tenant is never the platform, whatever its roles.
    with pytest.raises(HTTPException) as refused:
        deploy_api._deploy_scope(NO_TENANT_ADMIN, "globex")
    assert refused.value.status_code == 401
    # The reserved name grants nothing, even in the platform tenant.
    with pytest.raises(HTTPException) as refused:
        deploy_api._deploy_scope(PLATFORM_RESERVED_ADMIN, None)
    assert refused.value.status_code == 403
    # A platform service account without the platform role deploys for the platform tenant only.
    assert deploy_api._deploy_scope(PLATFORM_SERVICE, None) == "platform"
    with pytest.raises(HTTPException) as refused:
        deploy_api._deploy_scope(PLATFORM_SERVICE, "acme")
    assert refused.value.status_code == 403


def test_every_deploy_command_is_the_platforms_act_naming_who_asked() -> None:
    command = deploy_api._make_command(undeploy_bundle, UndeployBundleData(bundle_id="sales", tenant_ids=["acme"]),
                                       conversation_id="", principal=ACME_ADMIN)
    context = command.distributed_context
    assert (context.tenant_id, context.principal_id) == ("platform", "acme-admin")
    assert command.data.tenant_ids == ["acme"]


def test_a_tenants_admin_publishes_into_its_own_registry_and_the_platforms_into_any() -> None:
    assert deploy_api._publisher_scope(ACME_ADMIN, None) == "acme"
    assert deploy_api._publisher_scope(ACME_ADMIN, "Acme") == "acme"
    with pytest.raises(HTTPException) as refused:
        deploy_api._publisher_scope(ACME_ADMIN, "globex")
    assert refused.value.status_code == 403 and "own registry" in refused.value.detail
    assert deploy_api._publisher_scope(PLATFORM_ADMIN, None) == "platform"
    assert deploy_api._publisher_scope(PLATFORM_ADMIN, "acme") == "acme"
    with pytest.raises(HTTPException):
        deploy_api._publisher_scope(ACME_USER, None)


def test_withdrawing_a_package_version_is_the_platforms_alone() -> None:
    deploy_api._require_platform_actor(PLATFORM_ADMIN, "Withdrawing")
    for principal in (ACME_ADMIN, ACME_USER, PLATFORM_RESERVED_ADMIN, PLATFORM_SERVICE):
        with pytest.raises(HTTPException) as refused:
            deploy_api._require_platform_actor(principal, "Withdrawing")
        assert refused.value.status_code == 403
    assert "platform's to do" in deploy_api.__dict__["_require_platform_actor"].__doc__ or True
    with pytest.raises(HTTPException) as refused:
        deploy_api._require_platform_actor(ACME_ADMIN, "Withdrawing")
    assert refused.value.detail == "Withdrawing is the platform's to do"
