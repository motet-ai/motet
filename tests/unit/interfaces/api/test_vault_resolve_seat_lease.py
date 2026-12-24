"""
Motet - Vault Resolve Seat Lease Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A Firecracker seat presents a lease to /api/v1/vault/resolve instead of
    holding the platform vault master key. The lease fixes the tenant; a
    seat may resolve on behalf of a principal inside it, never for a
    platform-shared credential; a dead lease, any token that is not a
    lease, and a lease outside the Authorization header are 401; a resolve
    says where the API
    spent its time
    (``Server-Timing``); the tenant-KEK guard stays, a rotated KEK is served
    under the same tenant check, and a system tenant's KEK is looked up
    where it lives.

Dependencies:
    - motet.interfaces.api.v1.vault: _get_seat_lease_principal,
      _resolve_as, resolve_credential, _enforce_tenant_kek_scope,
      VaultResolveRequest
    - motet.core.distributed.seats.registry: SeatRegistry over
      MemorySeatStore, issuing real leases
    - get_vault_service, monkeypatched on the module

Usage:
    pytest tests/unit/interfaces/api/test_vault_resolve_seat_lease.py -q

Notes:
    - Async tests carry pytest.mark.asyncio; _request builds a bare request
      namespace with only the bearer header (and ``state``, where the
      dependency records its time).
    - The retrieve_credential fakes record the principal_id, tenant_id and
      credential_key resolved with; the tenant always comes from the lease.
    - System tenants (platform, discovery-tenant) pass the KEK guard and are
      looked up under their own tenant; all else stays in the caller's.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Optional

import pytest
from fastapi import HTTPException, Response

from motet.core.distributed.seats import registry as sr
from motet.core.security.vault_service import CredentialAccessResponse
from motet.interfaces.api.v1 import vault as vault_api


@pytest.fixture(autouse=True)
def _revocations(monkeypatch: pytest.MonkeyPatch):
    """The revocation store in memory (the platform reads it in Valkey)."""
    from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole

    store = mark_records_whole(MemoryRedis())
    monkeypatch.setattr("motet.core.security.user_grant_revocations._redis", lambda: store)
    return store


def _request(token: Optional[str]) -> SimpleNamespace:
    return SimpleNamespace(headers={"authorization": f"Bearer {token}"} if token else {}, query_params={},
                           state=SimpleNamespace())


async def _resolve(body, principal, headers=None, response=None):
    """The resolve endpoint with a request carrying only ``headers`` (the user grant header, when a test sets it)."""
    request = SimpleNamespace(headers=headers or {}, state=SimpleNamespace(vault_auth_ms=1.5))
    return await vault_api.resolve_credential(body, request, response or Response(), principal)


@pytest.fixture()
def registry():
    registry = sr.SeatRegistry(sr.MemorySeatStore())
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1")
    registry.record_start("broker_acme", role="device_broker", tenant_id="acme", host_id="h1")
    sr.set_seat_registry(registry)
    yield registry
    sr.set_seat_registry(None)


@pytest.mark.asyncio
async def test_a_lease_authenticates_as_its_seat_in_its_tenant(registry) -> None:
    token = registry.issue_lease("broker_acme")
    principal = await vault_api._get_seat_lease_principal(_request(token))
    assert (principal.id, principal.tenant_id) == ("seat:broker_acme", "acme")
    assert principal.claims["auth_type"] == "seat_lease" and principal.claims["seat_role"] == "device_broker"
    assert "seat:device_broker" in principal.roles


@pytest.mark.asyncio
async def test_only_a_live_lease_authenticates(registry) -> None:
    token = registry.issue_lease("core_w1")
    registry.record_release("core_w1", "hibernated", snapshot_id="tenant-acme-1")
    for refused in (token, "sl_never-issued", "ld_a-device-token", "eyJhbGciOi.jwt.token", None):
        with pytest.raises(HTTPException) as err:
            await vault_api._get_seat_lease_principal(_request(refused))
        assert err.value.status_code == 401 and "lease" in err.value.detail


def test_a_lease_may_resolve_on_behalf_of_a_principal_but_not_for_platform_credentials() -> None:
    from motet.core.distributed.tenant_keys import PLATFORM_VAULT_CREDENTIAL_IDS

    assert vault_api._resolve_as("seat:core_w1", "user-1", "zoom_oauth") == "user-1"
    assert vault_api._resolve_as("seat:core_w1", None, "zoom_oauth") == "seat:core_w1"
    platform_key = sorted(PLATFORM_VAULT_CREDENTIAL_IDS)[0]
    assert vault_api._resolve_as("seat:core_w1", "seat:core_w1", platform_key) == "seat:core_w1"
    with pytest.raises(HTTPException) as err:
        vault_api._resolve_as("seat:core_w1", "user-1", platform_key)
    assert err.value.status_code == 403


@pytest.mark.asyncio
async def test_a_lease_in_the_query_string_is_refused(registry) -> None:
    token = registry.issue_lease("core_w1")
    request = SimpleNamespace(headers={}, query_params={"token": token}, state=SimpleNamespace())
    with pytest.raises(HTTPException) as err:
        await vault_api._get_seat_lease_principal(request)
    assert err.value.status_code == 401


@pytest.mark.asyncio
async def test_resolve_runs_as_the_named_principal_inside_the_leases_tenant(registry, monkeypatch) -> None:
    seen = {}

    def _retrieve(access_request):
        seen.update(principal_id=access_request.principal_id, tenant_id=access_request.tenant_id,
                    credential_key=access_request.credential_key)
        return CredentialAccessResponse(success=True, credential_data={"access_token": "t"})

    monkeypatch.setattr(vault_api, "get_vault_service", lambda: SimpleNamespace(retrieve_credential=_retrieve))
    principal = await vault_api._get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    body = vault_api.VaultResolveRequest(credential_key="google_oauth_token", principal_id="user-1")
    response = Response()
    answer = await _resolve(body, principal, response=response)
    assert answer.found is True
    # Where the API spent the request's time, for the caller to compare with its round trip.
    timing = response.headers["Server-Timing"]
    assert timing.startswith("auth;dur=1.5, ") and "total;dur=" in timing
    # The tenant comes from the lease, never from the request: on-behalf-of cannot cross tenants.
    assert seen == {"principal_id": "user-1", "tenant_id": "acme", "credential_key": "google_oauth_token"}



@pytest.mark.asyncio
async def test_a_lease_cannot_resolve_a_platform_credential_as_another_principal(registry, monkeypatch) -> None:
    """Review item 27: platform-shared ids (the model API keys) are read from the platform's rows
    whatever the tenant, so naming ``system_admin`` handed a tenant seat the platform's keys."""
    asked = []
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: SimpleNamespace(
        retrieve_credential=lambda r: asked.append(r) or CredentialAccessResponse(success=True, credential_data={"k": "v"})))
    principal = await vault_api._get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    for key in ("openai_api_key", "anthropic_api_key", "github_personal_token"):
        with pytest.raises(HTTPException) as err:
            await _resolve(vault_api.VaultResolveRequest(credential_key=key, principal_id="system_admin"), principal)
        assert err.value.status_code == 403
    assert asked == []  # refused before the vault is asked
    # The seat as itself, and a tenant credential on a user's behalf, still resolve.
    await _resolve(vault_api.VaultResolveRequest(credential_key="openai_api_key"), principal)
    await _resolve(vault_api.VaultResolveRequest(credential_key="google_oauth_token", principal_id="user-1"), principal)
    assert [r.principal_id for r in asked] == [principal.id, "user-1"]


@pytest.mark.asyncio
async def test_a_bundle_seat_never_resolves_a_platform_credential(registry, monkeypatch) -> None:
    """A bundle seat runs author-chosen packages: the platform's shared keys never reach it, even as itself."""
    asked = []
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: SimpleNamespace(
        retrieve_credential=lambda r: asked.append(r) or CredentialAccessResponse(success=True, credential_data={"k": "v"})))
    registry.record_start("bundle_1", role="bundle", tenant_id="acme", host_id="h1", fields={"bundle_id": "sales"})
    principal = await vault_api._get_seat_lease_principal(_request(registry.issue_lease("bundle_1")))
    for key in ("openai_api_key", "anthropic_api_key", "github_personal_token"):
        with pytest.raises(HTTPException) as err:
            await _resolve(vault_api.VaultResolveRequest(credential_key=key), principal)
        assert err.value.status_code == 403
    assert asked == []
    # Its tenant's own credentials still resolve (its KEK decrypts its commands).
    await _resolve(vault_api.VaultResolveRequest(credential_key="encryption:tenant:acme"), principal)
    assert [r.credential_key for r in asked] == ["encryption:tenant:acme"]


@pytest.mark.asyncio
async def test_a_bundle_seat_never_resolves_a_provider_key(registry, monkeypatch) -> None:
    """Nor its tenant's own provider keys: only the tenant's worker seats make model calls."""
    asked = []
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: SimpleNamespace(
        retrieve_credential=lambda r: asked.append(r) or CredentialAccessResponse(success=True, credential_data={"k": "v"})))
    registry.record_start("bundle_2", role="bundle", tenant_id="acme", host_id="h1", fields={"bundle_id": "sales"})
    principal = await vault_api._get_seat_lease_principal(_request(registry.issue_lease("bundle_2")))
    for key in ("provider:openai", "provider:anthropic", "xai_api_key"):
        with pytest.raises(HTTPException) as err:
            await _resolve(vault_api.VaultResolveRequest(credential_key=key), principal)
        assert err.value.status_code == 403
    assert asked == []


@pytest.mark.asyncio
async def test_nothing_resolves_as_the_platform_tenant(registry, monkeypatch) -> None:
    """``platform`` is the control plane's namespace: a seat that says it runs as it is refused."""
    from motet.core.types import Principal

    asked = []
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: SimpleNamespace(
        retrieve_credential=lambda r: asked.append(r) or CredentialAccessResponse(success=True, credential_data={"k": "v"})))
    principal = Principal(id="seat:core_p1", roles=["seat:worker"], tenant_id="platform",
                          claims={"auth_type": "seat_lease", "seat_role": "worker"})
    with pytest.raises(HTTPException) as err:
        await _resolve(vault_api.VaultResolveRequest(credential_key="github_token"), principal)
    assert err.value.status_code == 403 and asked == []


@pytest.mark.asyncio
async def test_no_seat_resolves_a_webhook_signing_secret(registry, monkeypatch) -> None:
    """Only the API's webhook receiver reads them: a seat that could would forge deliveries."""
    asked = []
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: SimpleNamespace(
        retrieve_credential=lambda r: asked.append(r) or CredentialAccessResponse(success=True, credential_data={"k": "v"})))
    registry.record_start("bundle_3", role="bundle", tenant_id="acme", host_id="h1", fields={"bundle_id": "sales"})
    for seat in ("core_w1", "bundle_3"):
        principal = await vault_api._get_seat_lease_principal(_request(registry.issue_lease(seat)))
        with pytest.raises(HTTPException) as err:
            await _resolve(vault_api.VaultResolveRequest(credential_key="webhook:github"), principal)
        assert err.value.status_code == 403
    assert asked == []


@pytest.mark.asyncio
async def test_a_worker_seat_resolves_its_own_tenants_provider_key(registry, monkeypatch) -> None:
    asked = []
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: SimpleNamespace(
        retrieve_credential=lambda r: asked.append(r) or CredentialAccessResponse(
            success=True, credential_data={"kind": "api_key", "api_key": "sk-acme"})))
    principal = await vault_api._get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    answer = await _resolve(vault_api.VaultResolveRequest(credential_key="provider:openai"), principal)
    assert answer.found and answer.credential_data["api_key"] == "sk-acme"
    assert [(r.tenant_id, r.credential_key) for r in asked] == [("acme", "provider:openai")]


def _no_row(asked: list):
    return SimpleNamespace(retrieve_credential=lambda r: asked.append(r) or CredentialAccessResponse(
        success=False, credential_data=None, error_message="not found"))


@pytest.mark.asyncio
async def test_a_worker_seat_gets_the_platform_key_from_the_apis_configuration(registry, monkeypatch) -> None:
    """No seat carries the platform's provider keys: it asks, and the API answers from its row or its config."""
    asked: list = []
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: _no_row(asked))
    monkeypatch.setenv("MOTET_XAI_API_KEY", "sk-platform-xai")
    worker = await vault_api._get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    answer = await _resolve(vault_api.VaultResolveRequest(credential_key="xai_api_key"), worker)
    assert answer.found and answer.credential_data == {"api_key": "sk-platform-xai"}
    # A device broker seat makes no model calls: no configuration answer for it.
    broker = await vault_api._get_seat_lease_principal(_request(registry.issue_lease("broker_acme")))
    assert not (await _resolve(vault_api.VaultResolveRequest(credential_key="xai_api_key"), broker)).found


@pytest.mark.asyncio
async def test_an_own_keys_only_tenants_seat_never_gets_the_platform_key(registry, monkeypatch, memory_records) -> None:
    from motet.core.models.provider_policy import Allowance, PolicyDocument, ProviderTerms

    asked: list = []
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: _no_row(asked))
    monkeypatch.setenv("MOTET_XAI_API_KEY", "sk-platform-xai")
    monkeypatch.setenv("MOTET_OPENAI_API_KEY", "sk-platform-openai")
    record = memory_records["provider_policy"]
    record.put("acme", PolicyDocument(providers={"xai": ProviderTerms(platform_fallback=False)}), actor="t")
    worker = await vault_api._get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    with pytest.raises(HTTPException) as err:
        await _resolve(vault_api.VaultResolveRequest(credential_key="xai_api_key"), worker)
    assert err.value.status_code == 403 and asked == []
    # Its own tightening counts the same.
    record.put("acme", PolicyDocument(own_keys_only=["openai"]), actor="t")
    with pytest.raises(HTTPException):
        await _resolve(vault_api.VaultResolveRequest(credential_key="openai_api_key"), worker)
    # A used-up allowance that refuses.
    record.put("acme", PolicyDocument(allowance=Allowance(usd=1, on_exhausted="refuse")), actor="t")
    monkeypatch.setattr("motet.core.models.provider_policy.allowance_used", lambda tenant, allowance, **k: 1.0)
    with pytest.raises(HTTPException):
        await _resolve(vault_api.VaultResolveRequest(credential_key="openai_api_key"), worker)


@pytest.mark.asyncio
async def test_a_lease_cannot_read_another_tenants_kek(registry, monkeypatch) -> None:
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: pytest.fail("the guard runs before the vault"))
    principal = await vault_api._get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    with pytest.raises(HTTPException) as err:
        await _resolve(
            vault_api.VaultResolveRequest(credential_key="encryption:tenant:globex"), principal
        )
    assert err.value.status_code == 403


def test_a_rotated_kek_is_served_under_the_same_tenant_check() -> None:
    """``encryption:tenant:acme:v2`` is acme's kept key, not the key of a tenant called 'acme:v2'."""
    vault_api._enforce_tenant_kek_scope("encryption:tenant:acme:v2", "acme")  # allowed
    vault_api._enforce_tenant_kek_scope("encryption:tenant:discovery-tenant:v1", "acme")  # system tenant
    for key in ("encryption:tenant:globex:v2", "encryption:tenant:acme:previous", "encryption:tenant:acme:v0"):
        with pytest.raises(HTTPException) as err:
            vault_api._enforce_tenant_kek_scope(key, "acme")
        assert err.value.status_code == 403


def test_a_bundle_seat_gets_only_its_own_tenants_kek() -> None:
    """A bundle seat runs no MCP discovery: the shared discovery key is not handed to it."""
    vault_api._enforce_tenant_kek_scope("encryption:tenant:acme", "acme", bundle_seat=True)
    for key in ("encryption:tenant:discovery-tenant", "encryption:tenant:discovery-tenant:v1"):
        with pytest.raises(HTTPException) as err:
            vault_api._enforce_tenant_kek_scope(key, "acme", bundle_seat=True)
        assert err.value.status_code == 403


@pytest.mark.asyncio
async def test_a_system_tenants_kek_is_looked_up_where_it_lives(registry, monkeypatch) -> None:
    """The guard allows the shared ``discovery-tenant``, but the lookup ran inside the caller's
    tenant and found nothing (dev-ec2: no command could be decrypted)."""
    seen: list = []

    def _retrieve(access_request):
        seen.append((access_request.credential_key, access_request.tenant_id))
        return CredentialAccessResponse(success=True, credential_data={"key": "k"})

    monkeypatch.setattr(vault_api, "get_vault_service", lambda: SimpleNamespace(retrieve_credential=_retrieve))
    principal = await vault_api._get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    for key in ("encryption:tenant:discovery-tenant", "encryption:tenant:acme", "encryption:tenant:acme:v3", "github_personal_token"):
        await _resolve(vault_api.VaultResolveRequest(credential_key=key), principal)
    assert seen == [
        ("encryption:tenant:discovery-tenant", "discovery-tenant"),
        ("encryption:tenant:acme", "acme"),
        ("encryption:tenant:acme:v3", "acme"),
        ("github_personal_token", "acme"),  # everything else stays inside the caller's tenant
    ]



@pytest.mark.parametrize("tenant", ["platform", "platform:v1", "default", "default-tenant"])
def test_no_seat_reads_the_platform_or_default_keks(tenant: str) -> None:
    """Seats send and receive everything under their own tenant, so a lease is refused the
    platform key and the ``default`` fallbacks."""
    with pytest.raises(HTTPException) as err:
        vault_api._enforce_tenant_kek_scope(f"encryption:tenant:{tenant}", "acme")
    assert err.value.status_code == 403
    vault_api._enforce_tenant_kek_scope("encryption:tenant:discovery-tenant", "acme")  # the shared discovery tenant stays open


@pytest.mark.asyncio
async def test_no_seat_resolves_the_user_grant_signing_key(registry, monkeypatch) -> None:
    """A seat that could read the grant signing key could mint grants for any user."""
    from motet.core.security.user_grant_keys import USER_GRANT_KEY_CREDENTIAL_ID

    monkeypatch.setattr(vault_api, "get_vault_service", lambda: pytest.fail("the guard runs before the vault"))
    principal = await vault_api._get_seat_lease_principal(_request(registry.issue_lease("core_w1")))
    for asked_as in (None, "system"):
        with pytest.raises(HTTPException) as err:
            await _resolve(
                vault_api.VaultResolveRequest(credential_key=USER_GRANT_KEY_CREDENTIAL_ID, principal_id=asked_as), principal
            )
        assert err.value.status_code == 403



@pytest.mark.asyncio
async def test_resolving_for_a_user_checks_the_grant_the_seat_presents(registry, monkeypatch) -> None:
    """ADR-0158 slice 3: on a user's behalf, the seat presents the running command's grant."""
    from motet.core.security.user_grant_token import USER_GRANT_HEADER
    from motet.core.security.user_grants import GrantKeyRing, lease_confirmation, mint_user_grant

    ring = GrantKeyRing.generate()
    monkeypatch.setattr("motet.core.security.user_grant_keys.verifier_jwks", lambda: ring.jwks())
    monkeypatch.setattr(vault_api, "get_vault_service", lambda: SimpleNamespace(
        retrieve_credential=lambda r: CredentialAccessResponse(success=True, credential_data={"t": "v"})))
    token = registry.issue_lease("core_w1")
    principal = await vault_api._get_seat_lease_principal(_request(token))
    body = vault_api.VaultResolveRequest(credential_key="google_oauth_token", principal_id="user-1")
    good = {USER_GRANT_HEADER: mint_user_grant(ring, tenant_id="acme", principal_id="user-1", root="r1").reveal()}
    other_user = {USER_GRANT_HEADER: mint_user_grant(ring, tenant_id="acme", principal_id="user-2", root="r1").reveal()}
    other_seat = {USER_GRANT_HEADER: mint_user_grant(ring, tenant_id="acme", principal_id="user-1", root="r1",
                                                     cnf=lease_confirmation("sl_someone_else")).reveal()}
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "log")
    assert (await _resolve(body, principal)).found is True  # logged: missing
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "enforce")
    assert (await _resolve(body, principal, good)).found is True
    for headers in ({}, other_user, other_seat):
        with pytest.raises(HTTPException) as err:
            await _resolve(body, principal, headers)
        assert err.value.status_code == 403
    # As itself (no principal named) a seat needs no grant.
    assert (await _resolve(vault_api.VaultResolveRequest(credential_key="openai_api_key"), principal)).found is True
