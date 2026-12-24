"""
Motet - Identity provider sign-in tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    What the API makes of a bearer token from an organization's identity
    provider: the organization is named by the request, the person is a
    ``limited`` principal of the provider's project, a browser page's
    origin must be one the provider lists, only the routes the role's
    table opens answer, and which refusals count as failed sign-ins.
    Nothing but a provider gives the ``limited`` role. A person the
    organization disabled is refused with a token that verifies, and
    after they are enabled a token issued before it stays refused.

Dependencies:
    - motet.core.security.auth / motet.interfaces.api.shared.auth: the code under test
    - tests.fixtures.identity_providers: keys, tokens, a provider and the in-memory record

Usage:
    pytest tests/unit/interfaces/api/test_identity_provider_sign_in.py -q

Notes:
    - The stack's own issuer is set: a stack that names none accepts no
      provider's token.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional
from unittest.mock import patch

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.interfaces.api.shared.errors import register_error_handlers
from tests.fixtures.identity_providers import ORIGIN, a_provider, install, signed, signing_key

STACK_ISSUER = "https://id.motet.test/realms/motet"
ME = "/api/v1/identity/me"


@pytest.fixture
def key() -> Any:
    return signing_key()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any], key: Any) -> TestClient:
    monkeypatch.setenv("MOTET_JWT_ISSUER", STACK_ISSUER)
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "false")
    monkeypatch.setenv("MOTET_AUTH_FAILURE_LIMIT_PER_MINUTE", "2")
    monkeypatch.setenv("MOTET_RATE_LIMIT_BACKEND", "memory")
    memory_records["tenant"].seed("acme", "support")
    memory_records["tenant"].seed("demo-org")
    install(a_provider(public_keys=[key[1]]))
    from motet.interfaces.api.v1.identity import router as identity_router

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(identity_router)

    @app.get("/api/v1/people")
    async def people(principal: Principal = Depends(get_authenticated_principal)) -> Dict[str, Any]:
        return {"id": principal.id}

    return TestClient(app)


def _get(client: TestClient, token: str, *, organization: Optional[str] = "acme", origin: Optional[str] = None,
         path: str = ME) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    if organization:
        headers["X-Motet-Organization"] = organization
    if origin:
        headers["Origin"] = origin
    return client.get(path, headers=headers)


def test_a_providers_token_signs_a_limited_person_in_to_the_named_organization(client: TestClient, key: Any) -> None:
    answer = _get(client, signed(key[0], sub="user-17", name="Ada Lovelace", roles=["tenant-admin"]))
    assert answer.status_code == 200, answer.text
    me = answer.json()
    assert (me["id"], me["roles"], me["tenant_id"], me["display_name"]) == (
        "idp:portal:user-17", ["limited"], "acme", "Ada Lovelace")
    assert me["is_tenant_admin"] is False and me["is_platform_admin"] is False
    assert me["claims"]["provider"] == "portal" and "roles" not in me["claims"]


def test_the_request_names_the_organization(client: TestClient, key: Any) -> None:
    unnamed = _get(client, signed(key[0]), organization=None)
    assert unnamed.status_code == 400 and unnamed.json()["code"] == "organization_required"
    # The same token in an organization that has no such provider is an invalid token.
    assert _get(client, signed(key[0]), organization="demo-org").status_code == 401


def test_a_browser_page_must_be_at_one_of_the_providers_origins(client: TestClient, key: Any) -> None:
    token = signed(key[0])
    assert _get(client, token, origin=ORIGIN).status_code == 200
    assert _get(client, token, origin=ORIGIN.upper()).status_code == 200
    assert _get(client, token).status_code == 200  # a backend sends no Origin
    elsewhere = _get(client, token, origin="https://evil.example")
    assert elsewhere.status_code == 403 and elsewhere.json()["code"] == "access_denied"


def test_the_role_reaches_only_the_routes_its_table_opens(client: TestClient, key: Any) -> None:
    closed = _get(client, signed(key[0]), path="/api/v1/people")
    assert closed.status_code == 403 and closed.json()["code"] == "access_denied"
    assert "limited" in closed.text


def test_a_token_that_does_not_verify_counts_and_an_expired_one_does_not(client: TestClient, key: Any) -> None:
    other, _jwk = signing_key()
    expired = signed(key[0], issued=time.time() - 3600)
    for _ in range(4):
        answer = _get(client, expired)
        assert answer.status_code == 401 and answer.json()["detail"] == "token expired"
        assert 'error="invalid_token"' in answer.headers["www-authenticate"]
    forged = signed(other)
    assert [_get(client, forged).status_code for _ in range(3)] == [401, 401, 429]
    assert _get(client, signed(key[0])).status_code == 200  # the person is not locked out


def test_a_disabled_provider_signs_nobody_in(client: TestClient, key: Any, memory_records: Dict[str, Any]) -> None:
    from motet.core.security.identity_providers import forget_providers

    assert _get(client, signed(key[0])).status_code == 200
    memory_records["identity_providers"].set_disabled("acme", "portal", True)
    forget_providers("acme")
    assert _get(client, signed(key[0])).status_code == 401


@pytest.fixture
def grant_store(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The user-grant store in memory: disabling a person writes it before the cut-off record."""
    from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole

    store = mark_records_whole(MemoryRedis())
    monkeypatch.setattr("motet.core.security.user_grant_revocations._redis", lambda: store)
    return store


def test_a_disabled_persons_token_is_refused_and_not_counted(client: TestClient, key: Any, grant_store: Any) -> None:
    from motet.core.security.principal_cutoffs import disable_person

    token = signed(key[0], sub="user-17")
    assert _get(client, token).status_code == 200
    disable_person("acme", "idp:portal:user-17", actor="admin-1")
    for _ in range(4):  # more than the failed sign-in limit: a cut-off person is not a guessed credential
        answer = _get(client, token)
        assert answer.status_code == 403 and "disabled" in answer.json()["detail"]
    assert _get(client, signed(key[0], sub="user-17")).status_code == 403  # a new token is no way back in
    assert _get(client, signed(key[0], sub="user-18")).status_code == 200  # nobody else is cut off


def test_enabling_a_person_leaves_the_tokens_they_held_revoked(
        client: TestClient, key: Any, grant_store: Any, memory_records: Dict[str, Any]) -> None:
    from motet.core.security.principal_cutoffs import Cutoff, disable_person, enable_person, forget_cutoffs

    held = signed(key[0], sub="user-17", issued=time.time() - 60)
    assert _get(client, held).status_code == 200
    disable_person("acme", "idp:portal:user-17", actor="admin-1")
    enable_person("acme", "idp:portal:user-17", actor="admin-1")
    # They were enabled ten seconds ago: the token from a minute ago is revoked, one issued now is not.
    memory_records["principal_cutoffs"].rows[("acme", "idp:portal:user-17")] = Cutoff(False, time.time() - 10)
    forget_cutoffs("acme")
    for _ in range(4):  # not counted as failed sign-ins
        answer = _get(client, held)
        assert answer.status_code == 401 and answer.json()["detail"] == "token revoked"
        assert 'error_description="token revoked"' in answer.headers["www-authenticate"]
    assert _get(client, signed(key[0], sub="user-17")).status_code == 200


def test_signing_a_person_out_revokes_what_they_hold_and_nobody_elses(
        client: TestClient, key: Any, memory_records: Dict[str, Any]) -> None:
    from motet.core.security.principal_cutoffs import Cutoff, forget_cutoffs, sign_out_person

    held, other = signed(key[0], sub="user-17", issued=time.time() - 60), signed(key[0], sub="user-18")
    assert _get(client, held).status_code == 200 and _get(client, other).status_code == 200
    sign_out_person("acme", "idp:portal:user-17", actor="admin-1")
    memory_records["principal_cutoffs"].rows[("acme", "idp:portal:user-17")] = Cutoff(False, time.time() - 10)
    forget_cutoffs("acme")
    answer = _get(client, held)
    assert answer.status_code == 401 and answer.json()["detail"] == "token revoked"
    assert _get(client, signed(key[0], sub="user-17")).status_code == 200  # the token their app fetches next
    assert _get(client, other).status_code == 200


def test_cut_offs_that_cannot_be_read_answer_503(client: TestClient, key: Any, memory_records: Dict[str, Any]) -> None:
    from motet.core.security.principal_cutoffs import forget_cutoffs

    memory_records["principal_cutoffs"].fail = RuntimeError("catalog down")
    forget_cutoffs()
    for _ in range(4):
        assert _get(client, signed(key[0])).status_code == 503


def test_keys_or_a_record_that_cannot_be_read_answer_503_without_counting(
        client: TestClient, key: Any, memory_records: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security import identity_provider_tokens as tokens
    from motet.core.security.identity_providers import forget_providers

    def unreachable(url: str) -> Any:
        raise tokens.KeysUnavailable("the key endpoint answered 500")

    install(a_provider(jwks_url="https://login.acme.example/jwks.json"))
    monkeypatch.setattr(tokens, "provider_keys", tokens.ProviderKeys(fetch=unreachable))
    for _ in range(4):
        assert _get(client, signed(key[0])).status_code == 503
    memory_records["identity_providers"].fail = RuntimeError("catalog down")
    forget_providers()
    for _ in range(4):
        answer = _get(client, signed(key[0]))
        assert answer.status_code == 503 and "could not be read" in answer.json()["detail"]


def test_a_stack_that_names_no_issuer_accepts_no_providers_token(
        client: TestClient, key: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_JWT_ISSUER", "")
    assert _get(client, signed(key[0])).status_code == 401


def test_a_token_naming_the_stacks_own_issuer_is_never_a_providers(client: TestClient, key: Any) -> None:
    # Signed by the provider's key but claiming Motet's sign-in as issuer: verified as a sign-in token, and refused.
    assert _get(client, signed(key[0], iss=STACK_ISSUER)).status_code == 401


def test_nothing_but_a_provider_gives_the_limited_role(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    claims = {"sub": "person-1", "sid": "sid-1", "iss": STACK_ISSUER,
              "organization": {"acme": {"groups": ["/roles/limited", "/roles/tenant-admin"]}}}
    with patch("motet.core.security.auth._verify_jwt_token", return_value=claims):
        me = client.get(ME, headers={"Authorization": "Bearer eyJ.jwt.token", "X-Motet-Organization": "acme"}).json()
    assert me["roles"] == ["tenant-admin"]
    assert [entry["role"] for entry in me["ignored_roles"]] == ["limited"]
    # A development header naming the role does not carry it either.
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    dev = client.get(ME, headers={"X-Principal-Id": "ada", "X-Tenant-Id": "acme", "X-Roles": "limited"}).json()
    assert dev["roles"] == [] and [entry["role"] for entry in dev["ignored_roles"]] == ["limited"]


def test_a_principal_id_shaped_like_a_providers_person_is_not_one(client: TestClient,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    # Without the provider's claim the id alone gives nothing: the route list does not apply, and no role is carried.
    dev = client.get("/api/v1/people", headers={"X-Principal-Id": "idp:portal:user-17", "X-Tenant-Id": "acme"})
    assert dev.status_code == 200
