"""
Motet - Request project selection tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    Pins how a request chooses its project at the API boundary
    (``motet.interfaces.api.shared.projects`` through
    ``get_current_principal``):

    - ``X-Project-Id`` names it; absent, the token's project claim; absent,
      ``default``. ``X-Motet-Id`` is not a project header.
    - The project must be an active project of the caller's tenant in the
      catalog: unknown, disabled and another tenant's projects are all 404
      ``project_not_found``, and so is a tenant with no catalog entry.
    - A service account works only in its stored project; naming another
      is 403 ``access_denied``.
    - Any principal of the organization may use any of its active projects.
    - A project's status is cached briefly; the tenants API drops the cache
      when it changes a project.
    - Manage list filters with no project named cover every project.

Dependencies:
    - fastapi TestClient: a route behind ``get_current_principal``
    - cryptography / PyJWT: signed tokens for the claim rules
    - tests.fixtures.memory_catalog: the per-test project catalog (``memory_records``)

Usage:
    pytest tests/unit/interfaces/api/test_request_project.py -q

Notes:
    - The dev header login (``MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS``)
      stands in for a signed-in user where the token's claims do not matter.
"""

from __future__ import annotations

import time
from typing import Any, Dict
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared import auth as shared_auth
from motet.interfaces.api.shared import projects
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.api.shared.errors import register_error_handlers
from motet.interfaces.api.shared.scope import ManageAppScope, authorize_manage_app_scope

USER_HEADERS = {"X-Principal-Id": "ada", "X-Tenant-Id": "acme"}


def _app() -> TestClient:
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/whoami")
    async def whoami(principal: Principal = Depends(get_current_principal)) -> Dict[str, Any]:
        return {"tenant_id": principal.tenant_id, "project_id": principal.project_id}

    return TestClient(app)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    monkeypatch.setenv("MOTET_JWT_JWKS_URL", "")
    monkeypatch.setenv("MOTET_JWT_PUBLIC_KEY_PEM", "")
    monkeypatch.setenv("MOTET_API_KEY", "")
    monkeypatch.delenv("MOTET_PROJECT_ID", raising=False)
    return _app()


@pytest.fixture
def catalog(memory_records: Dict[str, Any]) -> Any:
    record = memory_records["tenant"]
    record.seed("acme", "research")
    record.seed("acme", "archive", status="disabled")
    record.seed("globex", "secret")
    return record


def _refused(response: Any, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["code"] == code


# --- the header ---------------------------------------------------------------


def test_no_header_runs_in_default(client: TestClient, catalog: Any) -> None:
    assert client.get("/whoami", headers=USER_HEADERS).json() == {"tenant_id": "acme", "project_id": "default"}


def test_the_header_names_an_active_project_of_the_callers_tenant(client: TestClient, catalog: Any) -> None:
    response = client.get("/whoami", headers={**USER_HEADERS, "X-Project-Id": "Research"})
    assert response.json() == {"tenant_id": "acme", "project_id": "research"}


def test_an_unknown_project_is_project_not_found(client: TestClient, catalog: Any) -> None:
    _refused(client.get("/whoami", headers={**USER_HEADERS, "X-Project-Id": "nope"}), 404, "project_not_found")


def test_a_disabled_project_refuses_requests(client: TestClient, catalog: Any) -> None:
    _refused(client.get("/whoami", headers={**USER_HEADERS, "X-Project-Id": "archive"}), 404, "project_not_found")


def test_another_tenants_project_is_project_not_found(client: TestClient, catalog: Any) -> None:
    _refused(client.get("/whoami", headers={**USER_HEADERS, "X-Project-Id": "secret"}), 404, "project_not_found")
    globex = {"X-Principal-Id": "bob", "X-Tenant-Id": "globex", "X-Project-Id": "secret"}
    assert client.get("/whoami", headers=globex).json() == {"tenant_id": "globex", "project_id": "secret"}


def test_a_tenant_without_a_catalog_entry_has_no_projects(client: TestClient, catalog: Any) -> None:
    _refused(client.get("/whoami", headers={"X-Principal-Id": "eve", "X-Tenant-Id": "initech"}), 404,
             "project_not_found")


def test_x_motet_id_is_not_a_project_header(client: TestClient, catalog: Any) -> None:
    response = client.get("/whoami", headers={**USER_HEADERS, "X-Motet-Id": "research"})
    assert response.json()["project_id"] == "default"


def test_the_server_default_project_comes_from_motet_project_id(
    client: TestClient, catalog: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOTET_PROJECT_ID", "research")
    assert client.get("/whoami", headers=USER_HEADERS).json()["project_id"] == "research"


# --- the token's claim ----------------------------------------------------------


@pytest.fixture
def signing_key(monkeypatch: pytest.MonkeyPatch) -> Any:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    monkeypatch.setenv("MOTET_JWT_PUBLIC_KEY_PEM", pem)
    monkeypatch.setenv("MOTET_JWT_JWKS_URL", "")
    monkeypatch.setenv("MOTET_JWT_ISSUER", "")
    monkeypatch.setenv("MOTET_JWT_AUDIENCE", "")
    monkeypatch.setenv("MOTET_JWT_ALG_ALLOWLIST", "RS256")
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "false")
    monkeypatch.setenv("MOTET_API_KEY", "")
    monkeypatch.delenv("MOTET_JWT_PROJECT_CLAIMS", raising=False)
    monkeypatch.delenv("MOTET_PROJECT_ID", raising=False)
    return key


def _bearer(key: Any, **claims: Any) -> Dict[str, str]:
    now = int(time.time())
    token = jwt.encode({"sub": "ada", "tid": "acme", "iat": now - 60, "exp": now + 3600, **claims}, key,
                       algorithm="RS256")
    return {"Authorization": f"Bearer {token}"}


def test_the_tokens_project_claim_is_used_without_a_header(signing_key: Any, catalog: Any) -> None:
    client = _app()
    assert client.get("/whoami", headers=_bearer(signing_key, project="research")).json()["project_id"] == "research"
    assert client.get("/whoami", headers=_bearer(signing_key, project_id="research")).json()["project_id"] == "research"


def test_the_header_wins_over_the_tokens_claim(signing_key: Any, catalog: Any) -> None:
    headers = {**_bearer(signing_key, project="research"), "X-Project-Id": "default"}
    assert _app().get("/whoami", headers=headers).json()["project_id"] == "default"


def test_an_environment_claim_does_not_name_a_project(signing_key: Any, catalog: Any) -> None:
    for claim in ("env", "environment", "deployment", "motet_id", "motet"):
        response = _app().get("/whoami", headers=_bearer(signing_key, **{claim: "research"}))
        assert response.json()["project_id"] == "default", claim


def test_a_claimed_project_that_is_disabled_refuses_requests(signing_key: Any, catalog: Any) -> None:
    _refused(_app().get("/whoami", headers=_bearer(signing_key, project="archive")), 404, "project_not_found")


# --- service accounts -----------------------------------------------------------


def _service_account(project_id: str) -> Principal:
    return Principal(id="service-account:ci", tenant_id="acme", project_id=project_id, roles=["ci"],
                     claims={"type": "service_account", "name": "ci"})


def test_a_service_account_works_in_its_stored_project(client: TestClient, catalog: Any) -> None:
    with patch.object(shared_auth, "extract_principal", return_value=_service_account("research")):
        assert client.get("/whoami").json()["project_id"] == "research"
        assert client.get("/whoami", headers={"X-Project-Id": "research"}).json()["project_id"] == "research"


def test_a_service_account_cannot_be_pointed_at_another_project(client: TestClient, catalog: Any) -> None:
    with patch.object(shared_auth, "extract_principal", return_value=_service_account("research")):
        _refused(client.get("/whoami", headers={"X-Project-Id": "default"}), 403, "access_denied")


def test_a_service_account_whose_project_is_disabled_is_refused(client: TestClient, catalog: Any) -> None:
    with patch.object(shared_auth, "extract_principal", return_value=_service_account("archive")):
        _refused(client.get("/whoami"), 404, "project_not_found")


# --- the status cache -------------------------------------------------------------


def test_a_status_is_cached_until_the_project_changes(client: TestClient, catalog: Any) -> None:
    headers = {**USER_HEADERS, "X-Project-Id": "research"}
    assert client.get("/whoami", headers=headers).status_code == 200
    catalog.projects[("acme", "research")]["status"] = "disabled"
    assert client.get("/whoami", headers=headers).status_code == 200  # within CACHE_SECONDS
    projects.forget_project_status("acme", "research")
    _refused(client.get("/whoami", headers=headers), 404, "project_not_found")


def test_a_catalog_that_cannot_be_read_is_unavailable(client: TestClient, catalog: Any) -> None:
    with patch.object(type(catalog), "get_project", side_effect=RuntimeError("postgres down")):
        _refused(client.get("/whoami", headers=USER_HEADERS), 503, "unavailable")


# --- Manage list filters ---------------------------------------------------------


def test_a_manage_filter_without_a_project_covers_every_project() -> None:
    member = Principal(id="ada", tenant_id="acme", project_id="research", roles=["tenant-admin"])
    assert authorize_manage_app_scope(member, ManageAppScope()) == ManageAppScope(tenant_id="acme", project_id=None)
    named = authorize_manage_app_scope(member, ManageAppScope(project_id="default"))
    assert named == ManageAppScope(tenant_id="acme", project_id="default")
