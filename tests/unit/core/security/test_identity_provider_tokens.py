"""
Motet - Identity provider token tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    What makes an identity provider's token acceptable (signature by one
    of the provider's keys with that key type's algorithm, issuer,
    audience, lifetime, subject), which refusals count as failed
    sign-ins, how a provider's keys are fetched and held, and the
    principal a verified token becomes.

Dependencies:
    - motet.core.security.identity_provider_tokens: the code under test
    - tests.fixtures.identity_providers: keys, tokens, a provider and an in-memory record

Usage:
    pytest tests/unit/core/security/test_identity_provider_tokens.py -q
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Tuple

import jwt
import pytest

from motet.core.security import identity_provider_tokens as tokens
from motet.core.security.identity_provider_tokens import (
    KEY_CACHE_SECONDS, KEY_REFETCH_SECONDS, KEY_STALE_SECONDS, KeysUnavailable, ProviderKeys, TokenRefused,
    provider_principal, unverified_issuer, verify_provider_token,
)
from tests.fixtures.identity_providers import AUDIENCE, ISSUER, a_provider, install, signed, signing_key


def _refusal(token: str, provider: Any, **kw: Any) -> TokenRefused:
    with pytest.raises(TokenRefused) as caught:
        verify_provider_token(token, provider, **kw)
    return caught.value


@pytest.mark.parametrize("kind,alg", [("EdDSA", "EdDSA"), ("ES256", "ES256"), ("RS256", "RS256"), ("RS256", "PS256")])
def test_a_token_signed_by_the_providers_key_verifies(kind: str, alg: str) -> None:
    private, jwk = signing_key(kind)
    claims = verify_provider_token(signed(private, alg=alg), a_provider(public_keys=[jwk]))
    assert (claims["sub"], claims["iss"], claims["aud"]) == ("user-1", ISSUER, AUDIENCE)


def test_another_key_or_another_algorithm_is_refused() -> None:
    private, jwk = signing_key()
    other, _other_jwk = signing_key()
    provider = a_provider(public_keys=[jwk])
    assert _refusal(signed(other), provider).status == 401
    # A shared-secret signature made from the public key, and an unsigned token, name algorithms no key type has.
    forged = jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": "user-1", "iat": 1, "exp": 2}, "x" * 32,
                        algorithm="HS256", headers={"kid": "k1"})
    unsigned = jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": "user-1"}, None, algorithm="none",
                          headers={"kid": "k1"})
    for token in (forged, unsigned, "not-a-jwt"):
        refused = _refusal(token, provider)
        assert (refused.status, refused.detail, refused.counted) == (401, "invalid token", True)
    # An RSA key does not verify a token that says ES256.
    rsa_private, rsa_jwk = signing_key("RS256")
    ec_private, _ec = signing_key("ES256")
    assert _refusal(signed(ec_private, alg="ES256"), a_provider(public_keys=[rsa_jwk])).status == 401


def test_the_key_is_chosen_by_key_id() -> None:
    first, first_jwk = signing_key(kid="k1")
    second, second_jwk = signing_key(kid="k2")
    both = a_provider(public_keys=[first_jwk, second_jwk])
    assert verify_provider_token(signed(second, kid="k2"), both)["sub"] == "user-1"
    assert _refusal(signed(second, kid="k9"), both).status == 401
    # No key id: only a provider with a single key can tell which one.
    assert _refusal(signed(first, kid=None), both).status == 401
    assert verify_provider_token(signed(first, kid=None), a_provider(public_keys=[first_jwk]))["sub"] == "user-1"


@pytest.mark.parametrize("claims,reason", [
    ({"iss": "https://elsewhere.example"}, "identity_provider_token_invalid"),
    ({"aud": "another-app"}, "identity_provider_token_audience"),
    ({"aud": None}, "identity_provider_token_audience"),
    ({"sub": "has spaces"}, "identity_provider_token_subject"),
    ({"sub": "x" * 129}, "identity_provider_token_subject"),
    ({"sub": None}, "identity_provider_token_invalid"),
    ({"iat": None}, "identity_provider_token_invalid"),
])
def test_a_claim_that_breaks_a_rule_is_a_counted_refusal(claims: Dict[str, Any], reason: str) -> None:
    private, jwk = signing_key()
    refused = _refusal(signed(private, **claims), a_provider(public_keys=[jwk]))
    assert (refused.status, refused.detail, refused.counted, refused.reason) == (401, "invalid token", True, reason)


def test_the_audience_may_be_a_list_or_another_claim() -> None:
    private, jwk = signing_key()
    assert verify_provider_token(signed(private, aud=["x", AUDIENCE]), a_provider(public_keys=[jwk]))
    by_client = a_provider(public_keys=[jwk], audience_claim="azp")
    assert verify_provider_token(signed(private, aud="an-api", azp=AUDIENCE), by_client)
    assert _refusal(signed(private, aud=AUDIENCE, azp="other"), by_client).reason == "identity_provider_token_audience"


def test_a_token_may_not_outlive_the_providers_limit() -> None:
    private, jwk = signing_key()
    provider = a_provider(public_keys=[jwk], max_token_seconds=300)
    assert verify_provider_token(signed(private, lifetime=300), provider)
    assert _refusal(signed(private, lifetime=301), provider).reason == "identity_provider_token_lives_too_long"


def test_an_expired_token_is_refused_without_counting_only_when_all_else_holds() -> None:
    private, jwk = signing_key()
    provider = a_provider(public_keys=[jwk])
    old = time.time() - 3600
    expired = _refusal(signed(private, issued=old), provider)
    assert (expired.status, expired.detail, expired.counted) == (401, "token expired", False)
    # Within the leeway it is still good.
    assert verify_provider_token(signed(private, issued=time.time() - 620), provider, leeway=60)
    # Expired and for another audience: an invalid token, counted.
    assert _refusal(signed(private, issued=old, aud="another-app"), provider).counted is True
    other, _jwk = signing_key()
    assert _refusal(signed(other, issued=old), provider).counted is True


class _Endpoint:
    """A key endpoint: what it serves now, and how often it was asked."""

    def __init__(self, *keys: Dict[str, Any]) -> None:
        self.keys: Tuple[Dict[str, Any], ...] = keys
        self.asked: List[str] = []
        self.down = False

    def __call__(self, url: str) -> Tuple[Dict[str, Any], ...]:
        self.asked.append(url)
        if self.down:
            raise KeysUnavailable("the key endpoint answered 500")
        return self.keys


def _held(*keys: Dict[str, Any]) -> Tuple[_Endpoint, List[float], ProviderKeys]:
    endpoint, clock = _Endpoint(*keys), [1000.0]
    return endpoint, clock, ProviderKeys(fetch=endpoint, clock=lambda: clock[0])


def test_fetched_keys_are_held_and_an_unknown_key_id_asks_again_at_most_once_a_minute() -> None:
    _p1, k1 = signing_key(kid="k1")
    _p2, k2 = signing_key(kid="k2")
    endpoint, clock, keys = _held(k1)
    provider = a_provider()
    assert keys.keys(provider, "k1") == (k1,) and keys.keys(provider, "k1") == (k1,)
    assert len(endpoint.asked) == 1
    # The provider rotates: the first token with the new key id asks again once the minute is up.
    endpoint.keys = (k1, k2)
    assert keys.keys(provider, "k2") == (k1,) and len(endpoint.asked) == 1
    clock[0] += KEY_REFETCH_SECONDS + 1
    assert keys.keys(provider, "k2") == (k1, k2) and len(endpoint.asked) == 2
    # Past the cache's life the next read refreshes whatever the key id.
    clock[0] += KEY_CACHE_SECONDS + 1
    assert keys.keys(provider, "k1") == (k1, k2) and len(endpoint.asked) == 3


def test_a_failing_endpoint_serves_held_keys_for_an_hour_then_nothing() -> None:
    _p1, k1 = signing_key()
    endpoint, clock, keys = _held(k1)
    provider = a_provider()
    keys.keys(provider)
    endpoint.down = True
    clock[0] += KEY_CACHE_SECONDS + 1
    assert keys.keys(provider) == (k1,)  # stale, still served
    asked = len(endpoint.asked)
    assert keys.keys(provider) == (k1,) and len(endpoint.asked) == asked  # not asked again within the minute
    clock[0] += KEY_STALE_SECONDS
    with pytest.raises(KeysUnavailable):
        keys.keys(provider)


def test_keys_that_cannot_be_read_refuse_503_without_counting_and_ask_once_a_minute() -> None:
    private, _jwk = signing_key()
    endpoint, clock, keys = _held()
    endpoint.down = True
    provider = a_provider()
    for _ in range(3):
        refused = _refusal(signed(private), provider, keys=keys)
        assert (refused.status, refused.counted, refused.reason) == (503, False, "identity_provider_keys_unavailable")
    assert len(endpoint.asked) == 1
    clock[0] += KEY_REFETCH_SECONDS + 1
    _refusal(signed(private), provider, keys=keys)
    assert len(endpoint.asked) == 2


def test_stored_keys_are_never_fetched_and_a_new_endpoint_drops_what_was_held() -> None:
    _p1, k1 = signing_key(kid="k1")
    _p2, k2 = signing_key(kid="k2")
    endpoint, _clock, keys = _held(k1)
    assert keys.keys(a_provider(public_keys=[k2])) == (k2,) and endpoint.asked == []
    keys.keys(a_provider())
    endpoint.keys = (k2,)
    assert keys.keys(a_provider(jwks_url="https://login.acme.example/v2/jwks.json")) == (k2,)
    assert endpoint.asked[-1] == "https://login.acme.example/v2/jwks.json"
    keys.forget()
    assert keys.keys(a_provider()) == (k2,) and len(endpoint.asked) == 3


def test_a_key_set_keeps_only_public_signing_keys() -> None:
    _p1, good = signing_key()
    _p2, for_encryption = signing_key(kid="enc")
    document = {"keys": [good, {**for_encryption, "use": "enc"}, {"kty": "oct", "k": "c2VjcmV0"}, "junk"]}
    assert tokens._usable_keys(document) == (good,)
    for bad in ({"keys": []}, {"keys": [{"kty": "oct", "k": "c2VjcmV0"}]}, {}, []):
        with pytest.raises(KeysUnavailable):
            tokens._usable_keys(bad)


def test_a_key_endpoint_is_https_at_a_public_address() -> None:
    with pytest.raises(KeysUnavailable, match="https"):
        tokens._fetch_public_json("http://login.acme.example/jwks.json")

    def private_address(host: str, port: int, *_a: Any, **_k: Any) -> List[Any]:
        import socket

        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", port))]

    with pytest.raises(KeysUnavailable):
        tokens._fetch_public_json("https://login.acme.example/jwks.json", resolve=private_address)


def test_discovery_reads_the_issuers_openid_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: List[str] = []

    def fetch(url: str) -> Any:
        asked.append(url)
        return {"jwks_uri": "https://login.acme.example/keys"}

    monkeypatch.setattr(tokens, "_fetch_public_json", fetch)
    assert tokens.discover_jwks_url(ISSUER + "/") == "https://login.acme.example/keys"
    assert asked == [ISSUER + "/.well-known/openid-configuration"]
    monkeypatch.setattr(tokens, "_fetch_public_json", lambda url: {"issuer": ISSUER})
    with pytest.raises(KeysUnavailable):
        tokens.discover_jwks_url(ISSUER)


def test_the_issuer_is_read_before_verifying_only_from_a_jwt() -> None:
    private, _jwk = signing_key()
    assert unverified_issuer(signed(private)) == ISSUER
    assert unverified_issuer(signed(private, iss=None)) is None
    assert unverified_issuer("mk_live_not_a_jwt") is None


def test_a_verified_token_is_a_limited_person_of_the_providers_project(monkeypatch: pytest.MonkeyPatch) -> None:
    private, jwk = signing_key()
    install(a_provider(public_keys=[jwk]))
    token = signed(private, sub="auth0|17", name="  Ada \n Lovelace ", roles=["tenant-admin"], tenant_id="other")
    principal, provider = provider_principal(token, ISSUER, tenant_id="acme")
    assert provider.provider_id == "portal"
    assert (principal.id, principal.roles, principal.tenant_id, principal.project_id) == (
        "idp:portal:auth0|17", ["limited"], "acme", "support")
    assert principal.display_name == "Ada Lovelace"
    assert principal.claims == {"provider": "portal", "name": "Ada Lovelace"}  # nothing else of the token's


def test_a_name_is_kept_only_when_the_provider_names_a_claim_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    private, jwk = signing_key()
    install(a_provider(public_keys=[jwk], name_claim="none"))
    principal, _provider = provider_principal(signed(private, name="Ada"), ISSUER, tenant_id="acme")
    assert principal.display_name is None and principal.claims == {"provider": "portal"}


def test_an_unknown_issuer_or_a_disabled_provider_is_an_invalid_token(monkeypatch: pytest.MonkeyPatch) -> None:
    private, jwk = signing_key()
    record = install(a_provider(public_keys=[jwk]))
    token = signed(private)
    for tenant_id, issuer in (("acme", "https://elsewhere.example"), ("demo-org", ISSUER)):
        with pytest.raises(TokenRefused) as caught:
            provider_principal(token, issuer, tenant_id=tenant_id)
        assert (caught.value.status, caught.value.reason) == (401, "identity_provider_unknown_issuer")
    record.set_disabled("acme", "portal", True)
    from motet.core.security.identity_providers import forget_providers

    forget_providers("acme")
    with pytest.raises(TokenRefused) as caught:
        provider_principal(token, ISSUER, tenant_id="acme")
    assert (caught.value.status, caught.value.reason, caught.value.counted) == (401, "identity_provider_disabled", True)
