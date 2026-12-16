"""
Motet - Device broker key in the vault tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A tenant's device broker key (``device_broker:key``): the platform
    mints it once in-process and reads its public half; on ``/resolve``
    only a lease of the tenant's device broker seat reads it; no seat
    writes or deletes it; the JWT vault API neither returns, writes
    nor lists it; ``motet.vault`` in bundle code refuses it.

Dependencies:
    - tests.fixtures.memory_vault: the vault service on a MemoryRedis
    - motet.interfaces.api.v1.vault: the router on a bare FastAPI app
    - motet.core.devices.keys: mint and read

Usage:
    pytest tests/unit/interfaces/api/test_vault_device_broker_key.py -q

Notes:
    - The seat principals carry the claims a lease resolves to; the seat
      registry is not what these tests exercise.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import motet.interfaces.api.v1.vault as vault_api
from motet.core.devices.keys import broker_public_key, ensure_broker_key
from motet.core.security.vault_service import CredentialScope, CredentialType
from motet.core.types import Principal
from motet_sdk.vault_ids import DEVICE_BROKER_KEY_ID, vault_platform_refusal

pytestmark = pytest.mark.unit


def _seat(role: str) -> Principal:
    return Principal(id=f"seat:core_{role}", tenant_id="acme", roles=["seat"],
                     claims={"auth_type": "seat_lease", "seat_role": role, "seat_id": f"core_{role}", "lease_hash": "h"})


BROKER_SEAT = _seat("device_broker")
ADMIN = Principal(id="acme-admin", tenant_id="acme", roles=["tenant-admin"])


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch):
    from tests.fixtures.memory_vault import memory_vault

    service, _ = memory_vault(monkeypatch)
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: service)
    monkeypatch.setattr(vault_api, "lease_bundle_id", lambda principal: None)
    return service


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(vault_api.router)
    app.dependency_overrides[vault_api._get_seat_lease_principal] = lambda: principal
    return TestClient(app)


def test_the_platform_mints_the_pair_once_and_reads_its_public_half(vault: Any) -> None:
    first = ensure_broker_key(vault, "acme")
    assert ensure_broker_key(vault, "acme") == first
    assert broker_public_key(vault, "acme") == first.public
    assert ensure_broker_key(vault, "globex").public != first.public


def test_only_the_tenants_device_broker_seat_resolves_the_key(vault: Any) -> None:
    keys = ensure_broker_key(vault, "acme")
    got = _client(BROKER_SEAT).post("/api/v1/vault/resolve", json={"credential_key": DEVICE_BROKER_KEY_ID})
    assert got.status_code == 200 and got.json()["found"] is True
    import base64

    assert base64.b64decode(got.json()["credential_data"]["private"]) == keys.private
    for principal in (_seat("worker"), _seat("bundle"), _seat("media")):
        refused = _client(principal).post("/api/v1/vault/resolve", json={"credential_key": DEVICE_BROKER_KEY_ID})
        assert refused.status_code == 403, principal.claims


@pytest.mark.parametrize("principal", [BROKER_SEAT, _seat("worker")], ids=["broker", "worker"])
def test_no_seat_writes_or_deletes_the_key(vault: Any, principal: Principal) -> None:
    ensure_broker_key(vault, "acme")
    stored = _client(principal).post("/api/v1/vault/store", json={
        "credential_key": DEVICE_BROKER_KEY_ID, "credential_data": {"private": "x"}, "scope": "tenant"})
    assert stored.status_code == 403
    deleted = _client(principal).post("/api/v1/vault/delete", json={"credential_key": DEVICE_BROKER_KEY_ID})
    assert deleted.status_code == 403


async def test_the_jwt_vault_api_neither_returns_nor_writes_the_key(vault: Any) -> None:
    ensure_broker_key(vault, "acme")
    store = vault_api.StoreCredentialRequest(
        credential_id=DEVICE_BROKER_KEY_ID, credential_data={"private": "x"}, credential_type=CredentialType.CUSTOM,
        scope=CredentialScope.TENANT)
    for call in (
        lambda: vault_api.store_credential(store, principal=ADMIN),
        lambda: vault_api.retrieve_credential(vault_api.RetrieveCredentialRequest(credential_key=DEVICE_BROKER_KEY_ID),
                                              principal=ADMIN),
        lambda: vault_api.delete_credential(vault_api.DeleteCredentialRequest(credential_id=DEVICE_BROKER_KEY_ID),
                                            principal=ADMIN),
    ):
        with pytest.raises(HTTPException) as refused:
            await call()
        assert refused.value.status_code == 403
    assert not vault_api._jwt_listed(DEVICE_BROKER_KEY_ID, platform_admin=True)


def test_bundle_code_cannot_reach_the_key() -> None:
    assert "device broker" in (vault_platform_refusal("get_credential", DEVICE_BROKER_KEY_ID) or "")
