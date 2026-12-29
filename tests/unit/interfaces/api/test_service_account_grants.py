"""
Motet - Service Account Management and Role Grant Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Unit tests for who may create, list and revoke service accounts over
    ``/api/v1/service-accounts`` and which roles they may grant. A tenant
    member is refused every route. A tenant admin (``tenant-admin``)
    manages its own tenant's accounts only and grants only roles it holds.
    A platform admin (``motet-admin`` in ``operator``) manages any tenant's
    accounts and, without ``tenant_id``, lists every tenant's;
    ``motet-admin`` goes only on an ``operator``-tenant account (never on a
    ``platform`` one), and the
    reserved names (``admin``, ``operator``, ``motet_admin``) on none.

Dependencies:
    - fastapi.testclient: exercises the router with an overridden principal
    - unittest.mock: stands in for ServiceAccountManager so no Redis or Postgres is needed
    - tests.fixtures.memory_redis: the real manager over in-memory Redis and
      the unit conftest's memory record, for the unfiltered platform listing
    - motet.interfaces.api.v1.service_accounts: the router under test

Usage:
    pytest tests/unit/interfaces/api/test_service_account_grants.py -q

Notes:
    - Every refusal asserts the manager was never asked to create or revoke,
      so a 403 cannot hide a write that already happened.
    - The tenant admin carries a ``tenant_scope=global`` claim in one case:
      no claim widens which tenant it manages.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.security.service_accounts import ServiceAccountToken
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.api.v1.service_accounts import router

PATH = "/api/v1/service-accounts"
MANAGER = "motet.interfaces.api.v1.service_accounts.get_service_account_manager"

MEMBER = Principal(id="acme-user", roles=["openid", "profile"], tenant_id="acme", project_id="prod")
TENANT_ADMIN = Principal(id="acme-admin", roles=["tenant-admin", "ci"], tenant_id="acme", project_id="prod")
GLOBAL_SCOPE_TENANT_ADMIN = Principal(
    id="acme-admin", roles=["tenant-admin"], tenant_id="acme", project_id="prod",
    claims={"tenant_scope": "global"},
)
PLATFORM_ADMIN = Principal(id="root", roles=["motet-admin"], tenant_id="operator", project_id="default")


@pytest.fixture(autouse=True)
def _project_catalog(memory_records) -> None:
    """The tenants accounts are created in, with their projects."""
    for tenant in ("acme", "globex"):
        memory_records["tenant"].seed(tenant, "prod")


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def _token(*, tenant_id: str, roles: List[str], created_by: str = "someone", project_id: str = "prod") -> ServiceAccountToken:
    now = datetime.now(timezone.utc)
    return ServiceAccountToken(
        id="sah_" + "0" * 32, name="ci", principal_id="service-account:ci", tenant_id=tenant_id,
        project_id=project_id, roles=roles, scope="deploy", created_at=now, expires_at=now + timedelta(days=1), created_by=created_by,
    )


@contextmanager
def _manager(existing: Optional[ServiceAccountToken] = None) -> Iterator[Mock]:
    manager = Mock()
    manager.create_service_account.return_value = "sa_new"
    manager.verify_service_account.side_effect = lambda _token: _token_from(manager)
    manager.get_service_account.return_value = existing
    manager.revoke_service_account.return_value = True
    manager.list_service_accounts.return_value = [existing] if existing else []
    with patch(MANAGER, return_value=manager):
        yield manager


def _token_from(manager: Mock) -> ServiceAccountToken:
    kwargs = manager.create_service_account.call_args.kwargs
    return _token(tenant_id=kwargs["tenant_id"], roles=kwargs["roles"], project_id=kwargs["project_id"])


def _create(principal: Principal, body: Dict[str, Any]) -> Any:
    with _manager() as manager:
        response = _client(principal).post(PATH, json={"name": "ci", **body})
    return response, manager


# ---------------------------------------------------------------------------
# A tenant member manages nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("roles", [[], ["member"], ["admin"], ["motet-admin"]])
def test_member_cannot_create(roles: List[str]) -> None:
    response, manager = _create(MEMBER, {"roles": roles})
    assert response.status_code == 403
    manager.create_service_account.assert_not_called()


def test_member_cannot_list_the_tenants_accounts() -> None:
    with _manager(_token(tenant_id="acme", roles=["admin"], created_by="root")) as manager:
        response = _client(MEMBER).get(PATH)
    assert response.status_code == 403
    manager.list_service_accounts.assert_not_called()


def test_member_cannot_revoke() -> None:
    with _manager(_token(tenant_id="acme", roles=[], created_by="acme-user")) as manager:
        response = _client(MEMBER).delete(f"{PATH}/sah_{'0' * 32}")
    assert response.status_code == 403
    manager.revoke_service_account.assert_not_called()


# ---------------------------------------------------------------------------
# A tenant admin: own tenant, roles it holds
# ---------------------------------------------------------------------------


def test_tenant_admin_creates_in_own_tenant_with_held_roles() -> None:
    response, manager = _create(TENANT_ADMIN, {"roles": ["ci"]})
    assert response.status_code == 201, response.text
    kwargs = manager.create_service_account.call_args.kwargs
    assert kwargs["tenant_id"] == "acme"
    assert kwargs["roles"] == ["ci"]
    assert kwargs["created_by"] == "acme-admin"


@pytest.mark.parametrize("read_back", [None, ConnectionError("no write is taken")])
def test_a_create_that_cannot_be_read_back_is_undone(read_back: Any) -> None:
    """The caller gets no token, so the account's row must not stay live in the record."""
    with _manager() as manager:
        if read_back is None:
            manager.verify_service_account.side_effect = lambda _token: None
        else:
            manager.verify_service_account.side_effect = read_back
        response = _client(TENANT_ADMIN).post(PATH, json={"name": "ci", "roles": ["ci"]})
    assert response.status_code == 500
    assert "sa_new" not in response.text
    manager.discard_created.assert_called_once_with("sa_new")


def test_an_erase_account_needs_the_admin_role_and_a_cost_account_needs_none() -> None:
    refused, manager = _create(TENANT_ADMIN, {"scope": "erase"})
    assert refused.status_code == 400 and "tenant-admin" in refused.json()["detail"]
    manager.create_service_account.assert_not_called()
    erase, manager = _create(TENANT_ADMIN, {"scope": "erase", "roles": ["tenant-admin"]})
    assert erase.status_code == 201, erase.text
    assert manager.create_service_account.call_args.kwargs["scope"] == "erase"
    cost, manager = _create(TENANT_ADMIN, {"scope": "cost"})
    assert cost.status_code == 201, cost.text
    assert (manager.create_service_account.call_args.kwargs["scope"],
            manager.create_service_account.call_args.kwargs["roles"]) == ("cost", [])
    assert _create(TENANT_ADMIN, {"scope": "everything"})[0].status_code == 422


def test_tenant_admin_creates_without_roles() -> None:
    response, manager = _create(TENANT_ADMIN, {})
    assert response.status_code == 201, response.text
    assert manager.create_service_account.call_args.kwargs["roles"] == []


@pytest.mark.parametrize("roles", [["motet-admin"], ["admin"], ["ci", "admin"]])
def test_tenant_admin_cannot_grant_platform_roles(roles: List[str]) -> None:
    response, manager = _create(TENANT_ADMIN, {"roles": roles})
    assert response.status_code == 403
    assert "Cannot grant" in response.json()["detail"]
    manager.create_service_account.assert_not_called()


@pytest.mark.parametrize("role", ["admin", "operator", "motet_admin"])
def test_nobody_grants_a_reserved_role_name(role: str) -> None:
    response, manager = _create(PLATFORM_ADMIN, {"roles": [role], "tenant_id": "operator"})
    assert response.status_code == 403
    assert "reserved" in response.json()["detail"]
    manager.create_service_account.assert_not_called()


@pytest.mark.parametrize("role", ["budget_admin", "finance"])
def test_tenant_admin_cannot_grant_a_role_it_does_not_hold(role: str) -> None:
    response, manager = _create(TENANT_ADMIN, {"roles": [role]})
    assert response.status_code == 403
    assert role in response.json()["detail"]
    manager.create_service_account.assert_not_called()


@pytest.mark.parametrize("principal", [TENANT_ADMIN, GLOBAL_SCOPE_TENANT_ADMIN])
def test_tenant_admin_cannot_create_in_another_tenant(principal: Principal) -> None:
    response, manager = _create(principal, {"roles": [], "tenant_id": "globex"})
    assert response.status_code == 403
    manager.create_service_account.assert_not_called()


@pytest.mark.parametrize("principal", [TENANT_ADMIN, GLOBAL_SCOPE_TENANT_ADMIN])
def test_tenant_admin_cannot_list_another_tenant(principal: Principal) -> None:
    with _manager() as manager:
        response = _client(principal).get(PATH, params={"tenant_id": "globex"})
    assert response.status_code == 403
    manager.list_service_accounts.assert_not_called()


@pytest.mark.parametrize("principal", [TENANT_ADMIN, GLOBAL_SCOPE_TENANT_ADMIN])
def test_tenant_admin_cannot_revoke_in_another_tenant(principal: Principal) -> None:
    with _manager(_token(tenant_id="globex", roles=[])) as manager:
        response = _client(principal).delete(f"{PATH}/sah_{'0' * 32}")
    assert response.status_code == 403
    manager.revoke_service_account.assert_not_called()


def test_tenant_admin_lists_every_account_of_own_tenant() -> None:
    with _manager(_token(tenant_id="acme", roles=["admin"], created_by="root")) as manager:
        response = _client(TENANT_ADMIN).get(PATH)
    assert response.status_code == 200
    manager.list_service_accounts.assert_called_once_with(tenant_id="acme", project_id=None)
    assert [a["roles"] for a in response.json()["service_accounts"]] == [["admin"]]


def test_tenant_admin_revokes_an_account_of_own_tenant() -> None:
    with _manager(_token(tenant_id="acme", roles=["ci"])) as manager:
        response = _client(TENANT_ADMIN).delete(f"{PATH}/sah_{'0' * 32}")
    assert response.status_code == 200
    manager.revoke_service_account.assert_called_once()


# ---------------------------------------------------------------------------
# A platform admin: any tenant, any role
# ---------------------------------------------------------------------------


def test_platform_admin_creates_in_any_tenant_with_a_tenants_roles() -> None:
    response, manager = _create(
        PLATFORM_ADMIN, {"roles": ["tenant-admin", "ci"], "tenant_id": "globex", "project_id": "prod"}
    )
    assert response.status_code == 201, response.text
    kwargs = manager.create_service_account.call_args.kwargs
    assert kwargs["tenant_id"] == "globex"
    assert kwargs["roles"] == ["tenant-admin", "ci"]


def test_the_platform_role_goes_only_on_an_operator_tenant_account() -> None:
    for tenant_id in ("globex", "platform"):
        refused, manager = _create(PLATFORM_ADMIN, {"roles": ["motet-admin"], "tenant_id": tenant_id, "project_id": "default"})
        assert refused.status_code == 403
        assert "'operator' tenant only" in refused.json()["detail"]
        manager.create_service_account.assert_not_called()
    created, manager = _create(PLATFORM_ADMIN, {"roles": ["motet-admin"]})
    assert created.status_code == 201, created.text
    assert manager.create_service_account.call_args.kwargs["tenant_id"] == "operator"


def test_platform_admin_lists_and_revokes_in_another_tenant() -> None:
    client = _client(PLATFORM_ADMIN)
    with _manager(_token(tenant_id="globex", roles=["ci"])) as manager:
        listed = client.get(PATH, params={"tenant_id": "globex"})
        revoked = client.delete(f"{PATH}/sah_{'0' * 32}")
    assert listed.status_code == 200
    manager.list_service_accounts.assert_called_once_with(tenant_id="globex", project_id=None)
    assert revoked.status_code == 200
    manager.revoke_service_account.assert_called_once()


def test_platform_admin_lists_every_tenants_accounts_without_a_filter() -> None:
    with _manager(_token(tenant_id="acme", roles=["ci"], created_by="root")) as manager:
        listed = _client(PLATFORM_ADMIN).get(PATH)
    assert listed.status_code == 200, listed.text
    manager.list_service_accounts.assert_called_once_with(tenant_id=None, project_id=None)
    assert [row["tenant_id"] for row in listed.json()["service_accounts"]] == ["acme"]


def test_platform_admin_sees_an_acme_account_through_the_real_manager() -> None:
    from motet.core.security.service_accounts import ServiceAccountManager
    from tests.fixtures.memory_redis import MemoryRedis

    manager = ServiceAccountManager(MemoryRedis())
    manager.create_service_account(
        name="audit-a-ci", tenant_id="acme", project_id="default", roles=["ci"], created_by="root",
    )
    with patch(MANAGER, return_value=manager):
        everyone = _client(PLATFORM_ADMIN).get(PATH)
        operator_only = _client(PLATFORM_ADMIN).get(PATH, params={"tenant_id": "operator"})
        acme_admin = _client(TENANT_ADMIN).get(PATH)

    assert everyone.status_code == 200, everyone.text
    assert [(r["name"], r["tenant_id"]) for r in everyone.json()["service_accounts"]] == [("audit-a-ci", "acme")]
    assert operator_only.json()["service_accounts"] == []
    assert [r["name"] for r in acme_admin.json()["service_accounts"]] == ["audit-a-ci"]
