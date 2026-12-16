"""
Motet - Bundle Secrets API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    ``/api/v1/bundles/{bundle}/secrets`` and ``/credentials/{id}``: a tenant's
    admin sets, replaces and clears the secrets the installed version's
    manifest declares, for its own tenant; a platform admin for any tenant
    it names; nobody else. A value is never returned: the status says set
    or not, when, by whom and the last four characters, and whether the
    bundle needs setup. Only a declared secret may be set. Each change is
    an audit row without the value. The space's rows are removed one by
    one, only through their own bundle; the deploy listing carries
    ``needs_setup`` and ``missing_secrets``.

Dependencies:
    - motet.interfaces.api.v1.bundles: the router on a bare FastAPI app
    - tests.fixtures.memory_vault: the vault service on a MemoryRedis
    - fastapi.testclient.TestClient

Usage:
    pytest tests/unit/interfaces/api/test_bundle_secrets_api.py -q

Notes:
    - The installed catalog is patched (``registry_views.catalog``); the
      registry is not what these tests exercise.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.bundles as bundles_api
import motet.interfaces.api.v1.vault as vault_api
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal

pytestmark = pytest.mark.unit

ACME_ADMIN = Principal(id="acme-admin", tenant_id="acme", roles=["tenant-admin"])
ACME_USER = Principal(id="acme-user", tenant_id="acme", roles=["user"])
GLOBEX_ADMIN = Principal(id="globex-admin", tenant_id="globex", roles=["tenant-admin"])
PLATFORM_ADMIN = Principal(id="motet-admin", tenant_id="operator", roles=["motet-admin"])

CATALOG = {"bundle_id": "crm", "secrets": [
    {"name": "api_key", "description": "The CRM key", "required": True},
    {"name": "region", "description": "", "required": False},
]}


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch):
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: service)
    return service


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> Dict[str, List[str]]:
    """``crm`` is installed for acme and globex; nothing else is installed anywhere."""
    holders = {"crm": ["acme", "globex"]}

    def _catalog(redis_client: Any, bundle_id: str, owner: Optional[str] = None) -> Optional[Dict[str, Any]]:
        return dict(CATALOG) if owner in holders.get(bundle_id, []) else None

    monkeypatch.setattr("motet.core.bundles.registry_views.catalog", _catalog)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: object())
    return holders


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope: seen.append(dict(envelope)))
    return seen


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(bundles_api.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


def test_a_tenant_admin_sets_replaces_and_clears_a_declared_secret(vault, installed, audits) -> None:
    client = _client(ACME_ADMIN)
    before = client.get("/api/v1/bundles/crm/secrets").json()
    assert before["needs_setup"] is True and before["missing"] == ["api_key"] and before["tenant_id"] == "acme"

    after = client.put("/api/v1/bundles/crm/secrets/api_key", json={"value": "crm-key-0000-1111"}).json()
    status = {s["name"]: s for s in after["secrets"]}
    assert after["needs_setup"] is False and after["missing"] == []
    assert status["api_key"]["set"] is True and status["api_key"]["last_four"] == "1111"
    assert status["api_key"]["set_by"] == "acme-admin" and status["api_key"]["set_at"]
    assert status["region"]["set"] is False

    replaced = client.put("/api/v1/bundles/crm/secrets/api_key", json={"value": "crm-key-2222-3333"}).json()
    assert {s["name"]: s for s in replaced["secrets"]}["api_key"]["last_four"] == "3333"
    # The bundle's code reads it from its own space.
    assert vault.read_tenant_row("acme", "bundle:crm:api_key")[1] == {"value": "crm-key-2222-3333"}

    cleared = client.delete("/api/v1/bundles/crm/secrets/api_key").json()
    assert cleared["needs_setup"] is True
    assert [a["command_type"] for a in audits] == [
        "api.bundle_secret_set", "api.bundle_secret_set", "api.bundle_secret_cleared"]
    assert all(a["task_id"] == "bundle:crm:api_key" and a["tenant_id"] == "acme" for a in audits)
    for answer in (before, after, replaced, cleared):
        assert "crm-key" not in repr(answer)
    assert all("crm-key" not in repr(a) for a in audits)


def test_only_a_declared_secret_of_an_installed_bundle(vault, installed) -> None:
    client = _client(ACME_ADMIN)
    assert client.put("/api/v1/bundles/crm/secrets/other", json={"value": "x"}).status_code == 404
    assert client.put("/api/v1/bundles/billing/secrets/api_key", json={"value": "x"}).status_code == 404
    assert client.get("/api/v1/bundles/billing/secrets").status_code == 404
    assert client.put("/api/v1/bundles/crm/secrets/api_key", json={"value": ""}).status_code == 422
    assert vault.tenant_credential_ids("acme") == []


def test_tenant_admins_act_for_their_own_tenant_and_platform_admins_for_any(vault, installed) -> None:
    assert _client(ACME_USER).get("/api/v1/bundles/crm/secrets").status_code == 403
    assert _client(ACME_ADMIN).put("/api/v1/bundles/crm/secrets/api_key?tenant_id=globex",
                                   json={"value": "x"}).status_code == 403
    answer = _client(PLATFORM_ADMIN).put("/api/v1/bundles/crm/secrets/api_key?tenant_id=globex",
                                         json={"value": "globex-key-12345678"})
    assert answer.status_code == 200 and answer.json()["tenant_id"] == "globex"
    assert vault.tenant_credential_ids("globex") == ["bundle:crm:api_key"]
    assert vault.tenant_credential_ids("acme") == []
    # Each tenant has its own value.
    assert _client(ACME_ADMIN).get("/api/v1/bundles/crm/secrets").json()["needs_setup"] is True
    assert _client(GLOBEX_ADMIN).get("/api/v1/bundles/crm/secrets").json()["needs_setup"] is False


def test_a_row_of_the_space_is_removed_only_through_its_bundle(vault, installed, audits) -> None:
    from motet.core.security.vault_service import CredentialScope, CredentialType

    vault.store_credential(credential_id="bundle:crm:user:ada:token", credential_data={"value": "tok-12345678"},
                           credential_type=CredentialType.CUSTOM, scope=CredentialScope.PRINCIPAL,
                           principal_id="ada", tenant_id="acme")
    client = _client(ACME_ADMIN)
    assert vault.tenant_credential_ids("acme") == ["bundle:crm:user:ada:token"]
    assert client.delete("/api/v1/bundles/billing/credentials/bundle:crm:user:ada:token").status_code == 400
    removed = client.delete("/api/v1/bundles/crm/credentials/bundle:crm:user:ada:token").json()
    assert removed["removed"] is True
    assert vault.tenant_credential_ids("acme") == []
    assert audits[-1]["command_type"] == "api.bundle_credential_removed"


def test_needs_setup_for_the_deploy_listing(vault, installed) -> None:
    assert bundles_api.needs_setup("acme", "crm", CATALOG) == {"needs_setup": True, "missing_secrets": ["api_key"]}
    assert bundles_api.needs_setup("acme", "crm", {"secrets": [CATALOG["secrets"][1]]}) == {
        "needs_setup": False, "missing_secrets": []}
    _client(ACME_ADMIN).put("/api/v1/bundles/crm/secrets/api_key", json={"value": "crm-key-12345678"})
    assert bundles_api.needs_setup("acme", "crm", CATALOG) == {"needs_setup": False, "missing_secrets": []}
