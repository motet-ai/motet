"""
Motet - Per-Organization Role Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Unit tests for roles per organization: a person signed in through the
    identity provider holds role ``R`` in organization ``O`` only through
    ``O``'s own group ``roles/R``, named under ``O`` in the token's
    membership claim, so an admin of one organization is a plain member of
    another (G229). Realm roles carry only
    ``motet-admin`` (and that only in ``operator``); any other realm role
    is ignored, with a reason that names the group to use.

Dependencies:
    - motet.core.security.platform_roles: organization_group_roles, identity_provider_roles
    - motet.core.security.auth: extract_principal_from_claims (the JWT role path)
    - motet.interfaces.api.shared.auth: is_tenant_admin / require_tenant_admin
    - fastapi.testclient: GET /api/v1/identity/me for an extracted principal

Usage:
    pytest tests/unit/core/security/test_organization_roles.py -q

Notes:
    - Claims mirror a Keycloak access token: ``organization`` (each
      organization the person belongs to, with its group paths relative to
      the organization) and ``roles`` (realm roles).
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from motet.core.config import Config
from motet.core.security.auth import extract_principal_from_claims
from motet.core.security.platform_roles import identity_provider_roles, organization_group_roles, removed_from
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import (
    get_authenticated_principal,
    is_platform_admin,
    is_tenant_admin,
    require_tenant_admin,
)

# Admin of acme, plain member of demo-org.
MEMBERSHIPS: Dict[str, Any] = {
    "acme": {"groups": ["/roles/tenant-admin", "/roles/approver"]},
    "demo-org": {},
}


@pytest.fixture
def config() -> Config:
    cfg = Config()
    cfg.tenant_id_map_json = None
    cfg.jwt_organization_claim = "organization"
    return cfg


def _claims(
    org: str, *, memberships: Dict[str, Any] = MEMBERSHIPS, roles: List[str] | None = None,
) -> Dict[str, Any]:
    return {
        "sub": "person-1",
        # One organization, as a sign-in that asked for it alone carries.
        "organization": {org: dict(memberships.get(org) or {})},
        "roles": roles if roles is not None else ["offline_access", "uma_authorization", "default-roles-motet"],
    }


def _me(principal: Principal) -> Dict[str, Any]:
    from motet.interfaces.api.v1.identity import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    response = TestClient(app).get("/api/v1/identity/me")
    assert response.status_code == 200, response.text
    return response.json()


def test_group_roles_come_only_from_the_organizations_role_groups() -> None:
    memberships = {
        "acme": {"groups": ["/roles/tenant-admin", "/roles/approver", "/prod", "/roles", "/roles/x/y", "/teams/roles"]},
        "demo-org": {},
        "globex": {"groups": ["/roles/auditor"]},
    }
    assert organization_group_roles(memberships, "acme") == ["tenant-admin", "approver"]
    assert organization_group_roles(memberships, "ACME") == ["tenant-admin", "approver"]
    assert organization_group_roles(memberships, "demo-org") == []
    assert organization_group_roles(memberships, None) == []


def test_a_bare_list_of_organizations_gives_no_role() -> None:
    assert organization_group_roles(["acme", "demo-org"], "acme") == []
    assert organization_group_roles(None, "acme") == []
    assert organization_group_roles({"acme": ["/roles/tenant-admin"]}, "acme") == []


def test_the_removed_group_marks_one_organization_and_gives_no_role() -> None:
    memberships = {"acme": {"groups": ["/removed", "/roles/approver"]}, "demo-org": {"groups": ["/teams/removed"]}}
    assert removed_from(memberships, "acme") and removed_from(memberships, "ACME")
    assert not removed_from(memberships, "demo-org") and not removed_from(memberships, "globex")
    assert not removed_from(["acme"], "acme") and not removed_from(None, "acme")
    assert organization_group_roles({"acme": {"groups": ["/removed"]}}, "acme") == []


def test_realm_group_paths_give_no_role() -> None:
    # The person's realm groups (the ``groups`` claim) are not where roles live.
    assert organization_group_roles({"acme": {"groups": ["/orgs/acme/roles/tenant-admin"]}}, "acme") == []


def test_a_mapped_tenant_id_reads_its_organizations_groups() -> None:
    memberships = {"acme-corp": {"groups": ["/roles/tenant-admin"]}}
    assert organization_group_roles(memberships, "tenant-7") == []
    assert organization_group_roles(memberships, "tenant-7", aliases=["acme-corp"]) == ["tenant-admin"]


def test_realm_roles_carry_only_the_platform_role() -> None:
    roles, ignored = identity_provider_roles(
        ["motet-admin", "tenant-admin", "ci", "offline_access", "default-roles-motet"], {"operator": {}}, "operator",
    )
    assert roles == ["motet-admin"]
    assert list(ignored) == ["tenant-admin", "ci"]
    assert "group roles/tenant-admin" in ignored["tenant-admin"]


def test_a_realm_role_also_held_through_the_group_is_not_reported() -> None:
    roles, ignored = identity_provider_roles(["tenant-admin"], MEMBERSHIPS, "acme")
    assert roles == ["tenant-admin", "approver"]
    assert ignored == {}


def test_an_admin_of_one_organization_is_a_plain_member_of_another(config: Config) -> None:
    in_acme = extract_principal_from_claims(_claims("acme"), config)
    assert in_acme.tenant_id == "acme"
    assert in_acme.roles == ["tenant-admin", "approver"]
    assert is_tenant_admin(in_acme, "acme")
    assert not is_tenant_admin(in_acme, "demo-org")

    in_demo = extract_principal_from_claims(_claims("demo-org"), config)
    assert in_demo.tenant_id == "demo-org"
    assert in_demo.roles == []
    assert not is_tenant_admin(in_demo, "demo-org")
    with pytest.raises(HTTPException) as refused:
        require_tenant_admin(in_demo, "demo-org")
    assert refused.value.status_code == 403
    body = _me(in_demo)
    assert (body["is_tenant_admin"], body["roles"], body["ignored_roles"]) == (False, [], [])


def test_a_realm_tenant_admin_grants_nothing_and_says_where_the_role_lives(config: Config) -> None:
    principal = extract_principal_from_claims(_claims("demo-org", roles=["tenant-admin"]), config)
    assert principal.roles == []
    assert not is_tenant_admin(principal, "demo-org")
    with pytest.raises(HTTPException) as refused:
        require_tenant_admin(principal, "demo-org")
    assert "group roles/tenant-admin" in refused.value.detail
    body = _me(principal)
    assert [item["role"] for item in body["ignored_roles"]] == ["tenant-admin"]
    assert "realm role" in body["ignored_roles"][0]["reason"]


def test_the_platform_role_stays_realm_wide_and_only_in_operator(config: Config) -> None:
    staff = extract_principal_from_claims(_claims("operator", memberships={"operator": {}}, roles=["motet-admin"]), config)
    assert staff.roles == ["motet-admin"]
    assert is_platform_admin(staff)

    elsewhere = extract_principal_from_claims(_claims("acme", roles=["motet-admin"]), config)
    assert elsewhere.roles == ["tenant-admin", "approver"]
    assert not is_platform_admin(elsewhere)
    assert elsewhere.claims["ignored_roles"] == ["motet-admin"]
    assert "applies only in the 'operator' organization" in _me(elsewhere)["ignored_roles"][0]["reason"]
