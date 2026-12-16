"""
Motet - Vault Ops Auth Tests (ADR-0066 / #68)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Proves vault list/stats do not fabricate a principal for
    unauthenticated callers; that a tenant's admin (``tenant-admin``) is
    listed each row's metadata, and sees no platform credential, while any
    other member gets only the names its own scope reaches; that no caller
    is listed a tenant encryption key, provider key or webhook secret; and
    that stats count every tenant's rows only for a platform admin naming
    no tenant, and otherwise the rows the listing shows for one tenant (a
    tenant admin's own).

Usage:
    pytest tests/unit/interfaces/api/test_vault_ops_auth.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.api.v1.vault import router


ADMIN = Principal(id="admin-user", roles=["tenant-admin"], tenant_id="acme")
USER = Principal(id="user-1", roles=["user"], tenant_id="acme")
PLATFORM_ADMIN = Principal(id="root", roles=["motet-admin"], tenant_id="operator")


def _app(principal: Principal | None) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    if principal is not None:
        app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def test_unauthenticated_list_is_401() -> None:
    response = _app(None).get("/api/v1/vault/credentials")
    assert response.status_code == 401


def test_unauthenticated_stats_is_401() -> None:
    response = _app(None).get("/api/v1/vault/stats")
    assert response.status_code == 401


def test_a_member_lists_the_names_its_scope_reaches_and_nothing_else() -> None:
    fake = MagicMock()
    fake.list_credentials.return_value = [_metadata(cid, home) for home, cid in _ROWS]
    with patch("motet.interfaces.api.v1.vault.get_vault_service", return_value=fake):
        response = _app(USER).get("/api/v1/vault/credentials")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["credentials"] == [{"credential_id": "zoom_oauth"}]
    assert body["bundle_spaces"] == [] and body["total_count"] == 1
    assert fake.list_credentials.call_args.kwargs["include_all"] is False


def test_a_member_of_another_tenant_lists_nothing_here() -> None:
    response = _app(USER).get("/api/v1/vault/credentials", params={"tenant_id": "globex"})
    assert response.status_code == 403


def test_non_admin_stats_is_403() -> None:
    response = _app(USER).get("/api/v1/vault/stats")
    assert response.status_code == 403


def test_admin_list_succeeds() -> None:
    fake = MagicMock()
    fake.list_credentials.return_value = []
    with patch("motet.interfaces.api.v1.vault.get_vault_service", return_value=fake):
        response = _app(ADMIN).get("/api/v1/vault/credentials")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "success"


def test_a_tenant_admin_lists_its_own_tenant_only() -> None:
    response = _app(ADMIN).get("/api/v1/vault/credentials", params={"tenant_id": "globex"})
    assert response.status_code == 403


# The rows a tenant's listing and its stats both start from: its own and the platform's.
_ROWS = [
    ("acme", "zoom_oauth"),
    ("acme", "encryption:tenant:acme"),
    ("acme", "encryption:tenant:acme:previous"),
    ("acme", "provider:openai"),
    ("acme", "webhook:github"),
    ("acme", "bundle:sales:crm_token"),
    ("motet", "openai_api_key"),
    ("motet", "platform:user_grant_signing_key"),
]


def _metadata(credential_id: str, tenant_id: str) -> SimpleNamespace:
    return SimpleNamespace(credential_id=credential_id, credential_type="api_key", scope="tenant",
                           principal_id="", tenant_id=tenant_id, project_id="",
                           description="", created_at="2026-10-08T00:00:00", expires_at=None, tags=[],
                           created_by="")


def _listed(principal: Principal) -> tuple[list[str], list[str]]:
    fake = MagicMock()
    fake.list_credentials.return_value = [_metadata(cid, home) for home, cid in _ROWS]
    with patch("motet.interfaces.api.v1.vault.get_vault_service", return_value=fake):
        response = _app(principal).get("/api/v1/vault/credentials", params={"tenant_id": "acme"})
    assert response.status_code == 200, response.text
    body = response.json()
    bundle_ids = [row["credential_id"] for space in body["bundle_spaces"] for row in space["credentials"]]
    return [c["credential_id"] for c in body["credentials"]], bundle_ids


def test_a_tenant_admin_is_not_listed_its_tenant_key_provider_keys_webhook_secrets_or_platform_rows() -> None:
    credentials, bundle_rows = _listed(ADMIN)
    assert credentials == ["zoom_oauth"]
    assert bundle_rows == ["bundle:sales:crm_token"]


def test_a_platform_admin_is_listed_platform_rows_but_no_tenant_key() -> None:
    credentials, _ = _listed(PLATFORM_ADMIN)
    assert sorted(credentials) == ["openai_api_key", "platform:user_grant_signing_key", "zoom_oauth"]
    assert not any(c.startswith("encryption:tenant:") for c in credentials)


def test_a_tenant_admin_stats_count_what_its_listing_shows() -> None:
    fake = MagicMock()
    fake.record.list_ids.return_value = _ROWS
    with patch("motet.interfaces.api.v1.vault.get_vault_service", return_value=fake):
        response = _app(ADMIN).get("/api/v1/vault/stats")
    assert response.status_code == 200, response.text
    assert response.json()["stats"] == {"total_credentials": 2, "active_credentials": 2, "expired_credentials": 0,
                                        "vault_status": "healthy"}
    fake.record.list_ids.assert_called_once_with(["acme", "motet"])


def test_a_tenant_admin_stats_of_another_tenant_is_403() -> None:
    fake = MagicMock()
    with patch("motet.interfaces.api.v1.vault.get_vault_service", return_value=fake):
        response = _app(ADMIN).get("/api/v1/vault/stats", params={"tenant_id": "globex"})
    assert response.status_code == 403
    fake.record.list_ids.assert_not_called()


def test_a_platform_admin_stats_for_one_tenant_count_its_listing() -> None:
    fake = MagicMock()
    fake.record.list_ids.return_value = _ROWS
    with patch("motet.interfaces.api.v1.vault.get_vault_service", return_value=fake):
        response = _app(PLATFORM_ADMIN).get("/api/v1/vault/stats", params={"tenant_id": "acme"})
    assert response.status_code == 200, response.text
    assert response.json()["stats"]["total_credentials"] == 4
    fake.record.list_ids.assert_called_once_with(["acme", "motet"])


def test_admin_stats_count_the_records_live_rows_without_reading_them() -> None:
    fake = MagicMock()
    fake.record.list_ids.return_value = [("motet", "openai_api_key"), ("acme", "zoom_oauth")]
    with patch("motet.interfaces.api.v1.vault.get_vault_service", return_value=fake):
        response = _app(PLATFORM_ADMIN).get("/api/v1/vault/stats")
    assert response.status_code == 200, response.text
    assert response.json()["stats"] == {"total_credentials": 2, "active_credentials": 2, "expired_credentials": 0,
                                        "vault_status": "healthy"}
    fake.list_credentials.assert_not_called()


def test_stats_report_an_error_when_the_record_does_not_answer() -> None:
    fake = MagicMock()
    fake.record.list_ids.side_effect = RuntimeError("vault record down")
    with patch("motet.interfaces.api.v1.vault.get_vault_service", return_value=fake):
        response = _app(PLATFORM_ADMIN).get("/api/v1/vault/stats")
    assert response.json()["status"] == "error" and response.json()["stats"]["vault_status"] == "error"
