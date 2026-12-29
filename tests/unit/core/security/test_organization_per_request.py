"""
Motet - Organization Per Request Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    One sign-in lists every organization the person belongs to; each
    request names the one it acts in with ``X-Motet-Organization``. Pins:
    the named membership becomes the tenant (with that organization's
    roles); a name the token does not list is 403
    ``organization_not_member``; several memberships and none named is 400
    ``organization_required``, never a default; one membership needs no
    header; a service account or API key naming another organization is
    403; ``GET /api/v1/identity/organizations`` lists the memberships
    without a header, named from Motet's tenant catalog (an organization
    with no tenant has no name). The claim is the bare list of aliases.
    Errors use the public error shape (``code``).

Dependencies:
    - fastapi.testclient: a route behind get_authenticated_principal, and the identity router
    - motet.core.security.auth: extract_principal (JWT verification patched to return claims)
    - motet.interfaces.api.shared.errors: register_error_handlers (the error shape)

Usage:
    pytest tests/unit/core/security/test_organization_per_request.py -q

Notes:
    - ``_verify_jwt_token`` is patched: what is under test is what the API
      makes of verified claims, not signature checks.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any, Dict, Optional
from unittest.mock import Mock, patch

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.interfaces.api.shared.errors import register_error_handlers

CLAIMS: Dict[str, Any] = {
    "sub": "person-1",
    "sid": "sid-1",
    # Keycloak's membership and organization-group mappers: each organization with its own group paths.
    "organization": {"acme": {"groups": ["/roles/tenant-admin"]}, "demo-org": {}},
}


class _Catalog:
    """Motet's tenant catalog holding acme only: demo-org is a Keycloak organization with no tenant."""

    def list_tenants(self, *, tenant_ids=None, **_kw):
        from types import SimpleNamespace

        return [SimpleNamespace(id="acme", name="Acme Corp")] if "acme" in (tenant_ids or set()) else []


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr("motet.core.tenancy.tenant_registry.TenantRegistry", _Catalog)
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "false")
    monkeypatch.setenv("MOTET_JWT_TENANT_ID_MAP_JSON", "")
    monkeypatch.setenv("MOTET_API_KEY", "the-key")
    from motet.interfaces.api.v1.identity import router as identity_router

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(identity_router)

    @app.get("/whoami")
    async def whoami(principal: Principal = Depends(get_authenticated_principal)) -> Dict[str, Any]:
        return {"tenant_id": principal.tenant_id, "roles": principal.roles}

    return TestClient(app)


def _get(client: TestClient, path: str, organization: Optional[str] = None, claims: Optional[Dict[str, Any]] = None,
         bearer: str = "eyJ.jwt.token"):
    headers = {"Authorization": f"Bearer {bearer}"}
    if organization is not None:
        headers["X-Motet-Organization"] = organization
    with patch("motet.core.security.auth._verify_jwt_token", return_value=dict(claims or CLAIMS)):
        return client.get(path, headers=headers)


def test_the_named_membership_is_the_tenant_with_its_roles(client: TestClient) -> None:
    acme = _get(client, "/whoami", "acme")
    assert acme.status_code == 200, acme.text
    assert acme.json() == {"tenant_id": "acme", "roles": ["tenant-admin"]}
    demo = _get(client, "/whoami", "Demo-Org")
    assert demo.json() == {"tenant_id": "demo-org", "roles": []}


@pytest.fixture
def grant_store(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The user-grant store in memory: disabling a person writes it before the cut-off record."""
    from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole

    store = mark_records_whole(MemoryRedis())
    monkeypatch.setattr("motet.core.security.user_grant_revocations._redis", lambda: store)
    return store


def test_a_disabled_member_is_refused_in_that_organization_with_a_token_that_verifies(
        client: TestClient, grant_store: Any) -> None:
    from motet.core.security.principal_cutoffs import disable_person, enable_person

    now = int(time.time())
    held = {**CLAIMS, "iat": now - 60}
    assert _get(client, "/whoami", "acme", claims=held).status_code == 200
    disable_person("acme", "person-1", actor="admin-9")
    for _ in range(4):  # a genuine credential: refused, never counted as a failed sign-in
        refused = _get(client, "/whoami", "acme", claims=held)
        assert refused.status_code == 403 and "disabled" in refused.json()["detail"]
    assert _get(client, "/whoami", "acme", claims={**CLAIMS, "iat": now + 5}).status_code == 403  # a renewed token too
    assert _get(client, "/whoami", "demo-org", claims=held).status_code == 200  # their other organization
    assert _get(client, "/whoami", "acme", claims={**held, "sub": "person-2"}).status_code == 200
    # Enabled again: what they held stays refused, and the token a renewal gives them works.
    enable_person("acme", "person-1", actor="admin-9")
    revoked = _get(client, "/whoami", "acme", claims=held)
    assert revoked.status_code == 401 and revoked.json()["detail"] == "token revoked"
    assert 'error_description="token revoked"' in revoked.headers["www-authenticate"]
    assert _get(client, "/whoami", "acme", claims={**CLAIMS, "iat": now + 5}).status_code == 200


def test_a_member_signed_out_everywhere_needs_a_token_issued_since(client: TestClient) -> None:
    from motet.core.security.principal_cutoffs import sign_out_person

    now = int(time.time())
    sign_out_person("acme", "person-1", actor="admin-9")
    assert _get(client, "/whoami", "acme", claims={**CLAIMS, "iat": now - 60}).status_code == 401
    assert _get(client, "/whoami", "acme", claims=CLAIMS).status_code == 401  # no issue time: older than anything
    assert _get(client, "/whoami", "acme", claims={**CLAIMS, "iat": now + 5}).status_code == 200
    assert _get(client, "/whoami", "demo-org", claims={**CLAIMS, "iat": now - 60}).status_code == 200


def test_a_cut_off_record_that_cannot_be_read_refuses_everyone_with_503(
        client: TestClient, memory_records: Dict[str, Any]) -> None:
    memory_records["principal_cutoffs"].fail = RuntimeError("catalog down")
    for _ in range(4):
        answer = _get(client, "/whoami", "acme")
        assert answer.status_code == 503 and "could not be read" in answer.json()["detail"]


def test_a_disabled_service_account_is_refused_and_signing_it_out_does_nothing(
        client: TestClient, grant_store: Any) -> None:
    from motet.core.security.principal_cutoffs import disable_person, sign_out_person
    from motet.core.security.service_accounts import ServiceAccountToken

    account = ServiceAccountToken(
        id="sa_20261218_abc123_ci", name="ci", principal_id="service-account:ci", tenant_id="acme",
        project_id="default", roles=["user"], scope="api", created_at=datetime.utcnow(),
        expires_at=datetime.utcnow() + timedelta(days=30), created_by="admin-9",
    )

    def call() -> Any:
        manager = Mock()
        manager.verify_service_account.return_value = account
        with patch("motet.core.security.service_accounts.ServiceAccountManager", return_value=manager), \
                patch("motet.core.distributed.redis_manager.get_sync_redis_client", return_value=Mock()):
            return client.get("/whoami", headers={"Authorization": f"Bearer {account.id}"})

    assert call().status_code == 200
    sign_out_person("acme", "service-account:ci", actor="admin-9")
    assert call().status_code == 200  # its key has no issue time; delete the key to end it
    disable_person("acme", "service-account:ci", actor="admin-9")
    refused = call()
    assert refused.status_code == 403 and "disabled" in refused.json()["detail"]


def test_an_organization_that_removed_the_person_is_not_a_membership(client: TestClient) -> None:
    removed = {**CLAIMS, "organization": {"acme": {"groups": ["/removed", "/roles/tenant-admin"]}, "demo-org": {}}}
    refused = _get(client, "/whoami", "acme", claims=removed)
    assert refused.status_code == 403 and refused.json()["code"] == "organization_not_member"
    # Their other organization still works, and is now the only one, so it needs no header.
    assert _get(client, "/whoami", "demo-org", claims=removed).json() == {"tenant_id": "demo-org", "roles": []}
    assert _get(client, "/whoami", claims=removed).json() == {"tenant_id": "demo-org", "roles": []}


def test_a_person_removed_from_their_only_organization_is_refused_whatever_else_the_token_says(
    client: TestClient,
) -> None:
    gone = {**CLAIMS, "organization": {"acme": {"groups": ["/removed"]}}, "orgs": ["/orgs/acme"],
            "groups": ["/orgs/acme"]}
    for organization in ("acme", None):
        refused = _get(client, "/whoami", organization, claims=gone)
        assert refused.status_code == 403 and refused.json()["code"] == "organization_not_member"


def test_an_organization_the_token_does_not_list_is_refused(client: TestClient) -> None:
    resp = _get(client, "/whoami", "globex")
    assert resp.status_code == 403
    assert resp.json()["code"] == "organization_not_member"
    assert "globex" in resp.json()["detail"]


def test_several_memberships_and_none_named_is_organization_required(client: TestClient) -> None:
    for organization in (None, ""):
        resp = _get(client, "/whoami", organization)
        assert resp.status_code == 400
        assert resp.json()["code"] == "organization_required"
        assert "acme" in resp.json()["detail"] and "demo-org" in resp.json()["detail"]


def test_one_membership_needs_no_header_and_refuses_another(client: TestClient) -> None:
    one = {**CLAIMS, "organization": {"acme": {"id": "acme-id"}}}
    assert _get(client, "/whoami", None, one).json()["tenant_id"] == "acme"
    assert _get(client, "/whoami", "acme", one).json()["tenant_id"] == "acme"
    assert _get(client, "/whoami", "demo-org", one).json()["code"] == "organization_not_member"


def test_a_single_tenant_claim_must_match_the_named_organization(client: TestClient) -> None:
    claims = {"sub": "person-1", "tenant_id": "acme"}
    assert _get(client, "/whoami", None, claims).json()["tenant_id"] == "acme"
    assert _get(client, "/whoami", "demo-org", claims).json()["code"] == "organization_not_member"


def test_the_organization_list_needs_no_header(client: TestClient) -> None:
    resp = _get(client, "/api/v1/identity/organizations")
    assert resp.status_code == 200, resp.text
    # Names come from Motet's catalog, not the token; demo-org has no tenant there.
    assert resp.json() == {"organizations": [{"id": "acme", "name": "Acme Corp"}, {"id": "demo-org", "name": None}]}
    # /me acts in one organization, so it needs one named.
    assert _get(client, "/api/v1/identity/me").json()["code"] == "organization_required"
    me = _get(client, "/api/v1/identity/me", "demo-org").json()
    assert (me["tenant_id"], me["is_tenant_admin"], me["organization_name"]) == ("demo-org", False, None)
    assert _get(client, "/api/v1/identity/me", "acme").json()["organization_name"] == "Acme Corp"


def test_an_api_key_is_its_one_organization(client: TestClient) -> None:
    assert client.get("/whoami", headers={"X-API-Key": "the-key"}).json()["tenant_id"] == "operator"
    ok = client.get("/whoami", headers={"X-API-Key": "the-key", "X-Motet-Organization": "operator"})
    assert ok.json()["tenant_id"] == "operator"
    refused = client.get("/whoami", headers={"X-API-Key": "the-key", "X-Motet-Organization": "acme"})
    assert (refused.status_code, refused.json()["code"]) == (403, "organization_not_member")
    listed = client.get("/api/v1/identity/organizations", headers={"X-API-Key": "the-key"})
    assert listed.json() == {"organizations": [{"id": "operator", "name": None}]}


def test_a_service_account_naming_another_organization_is_refused(client: TestClient) -> None:
    from motet.core.security.service_accounts import ServiceAccountToken

    token = ServiceAccountToken(
        id="sah_1", name="ci", principal_id="service-account:ci", tenant_id="acme", project_id="default",
        roles=["ci"], scope="api", created_at=datetime.utcnow(), expires_at=datetime.utcnow() + timedelta(days=1),
        created_by="person-1",
    )
    manager = Mock()
    manager.verify_service_account.return_value = token
    with patch("motet.core.security.service_accounts.ServiceAccountManager", return_value=manager), \
            patch("motet.core.distributed.redis_manager.get_sync_redis_client", return_value=Mock()):
        own = client.get("/whoami", headers={"Authorization": "Bearer sa_x", "X-Motet-Organization": "acme"})
        other = client.get("/whoami", headers={"Authorization": "Bearer sa_x", "X-Motet-Organization": "demo-org"})
    assert own.json() == {"tenant_id": "acme", "roles": ["ci"]}
    assert (other.status_code, other.json()["code"]) == (403, "organization_not_member")


@pytest.mark.parametrize("scope, path, status", [
    ("deploy", "/api/v1/deploy/packages", 200),
    ("deploy", "/api/v1/deploy", 200),
    ("deploy", "/api/v1/identity/me", 200),
    ("deploy", "/api/v1/chat", 403),
    ("deploy", "/api/v1/deployments-elsewhere", 403),
    ("deploy", "/whoami", 403),
    ("api", "/api/v1/chat", 200),
    ("api", "/api/v1/deploy/packages", 200),
    ("cost", "/api/v1/cost/people", 200),
    ("cost", "/api/v1/chat", 403),
    ("erase", "/api/v1/cost/people", 403),
    ("erase", "/api/v1/identity/me", 200),
])
def test_a_service_accounts_scope_decides_the_routes_it_reaches(client: TestClient, scope: str, path: str,
                                                                  status: int) -> None:
    from motet.core.security.service_accounts import ServiceAccountToken

    app = client.app
    for route in ("/api/v1/deploy/packages", "/api/v1/deploy", "/api/v1/chat", "/api/v1/deployments-elsewhere",
                  "/api/v1/cost/people"):
        app.add_api_route(route, lambda principal=Depends(get_authenticated_principal): {"ok": True})
    token = ServiceAccountToken(
        id="sah_1", name="ci", principal_id="service-account:ci", tenant_id="acme", project_id="default",
        roles=[], scope=scope, created_at=datetime.utcnow(), expires_at=datetime.utcnow() + timedelta(days=1),
        created_by="person-1",
    )
    manager = Mock()
    manager.verify_service_account.return_value = token
    with patch("motet.core.security.service_accounts.ServiceAccountManager", return_value=manager), \
            patch("motet.core.distributed.redis_manager.get_sync_redis_client", return_value=Mock()):
        answer = client.get(path, headers={"Authorization": "Bearer sa_x"})
    assert answer.status_code == status, answer.text
    if status == 403:
        reach = {"deploy": "the deploy routes", "cost": "the cost reads", "erase": "deleting all of a person's data"}
        assert f"scope is '{scope}': it can call only {reach[scope]}" in answer.json()["detail"]


def test_the_tenant_mapping_runs_once_per_request_not_per_membership(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.security import auth as auth_module

    calls: list = []
    real = auth_module.resolve_tenant_id

    def counting(cfg: Any, raw: Any, claims: Dict[str, Any]) -> Any:
        calls.append(raw)
        return real(cfg, raw, claims)

    monkeypatch.setattr(auth_module, "resolve_tenant_id", counting)
    many = {**CLAIMS, "organization": [f"org-{i}" for i in range(20)] + ["acme"]}
    assert _get(client, "/whoami", "acme", many).json()["tenant_id"] == "acme"
    assert calls == ["acme"]


def test_a_configured_mapping_still_matches_a_mapped_id(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_TENANT_ID_MAP_JSON", '{"acme-kc": "acme"}')
    claims = {**CLAIMS, "organization": ["acme-kc", "demo-org"]}
    assert _get(client, "/whoami", "acme", claims).json()["tenant_id"] == "acme"
    assert _get(client, "/whoami", "acme-kc", claims).json()["tenant_id"] == "acme"
