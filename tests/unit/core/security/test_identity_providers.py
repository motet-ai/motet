"""
Motet - Identity provider record tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    The shape rules of an organization's identity provider
    (``provider_from_fields``), what a stored public key may be, what an
    origin may be, the cached reads authentication and CORS make, and how
    a person such a provider signed in is named.

Dependencies:
    - motet.core.security.identity_providers / provider_principals: the code under test
    - tests.fixtures.identity_providers: keys, a provider and an in-memory record

Usage:
    pytest tests/unit/core/security/test_identity_providers.py -q
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from motet.core.security import identity_providers
from motet.core.security.identity_providers import (
    IdentityProviderInvalid, allowed_origins, cached_origins, forget_providers, origin_refusal,
    provider_for_issuer, provider_from_fields, public_key_refusal, tenant_provider, tenant_providers,
)
from motet.core.security.provider_principals import principal_provider, provider_id_of, provider_principal_id
from tests.fixtures.identity_providers import ISSUER, ORIGIN, a_provider, install, signing_key

FIELDS = {
    "provider_id": "portal", "issuer": ISSUER, "audiences": ["acme-portal"], "project_id": "support",
    "surfaces": ["partner_portal"], "jwks_url": "https://login.acme.example/jwks.json",
}


def test_a_provider_keeps_its_fields_and_defaults() -> None:
    provider = provider_from_fields("Acme", {**FIELDS, "origins": ["HTTPS://Portal.Acme.Example"]})
    assert (provider.tenant_id, provider.provider_id, provider.issuer) == ("acme", "portal", ISSUER)
    assert provider.audience_claim == "aud" and provider.max_token_seconds == 3600 and provider.name_claim == "name"
    assert provider.origins == (ORIGIN,) and provider.public_keys == () and provider.enabled
    assert provider.daily_limit_usd is None and provider.monthly_limit_usd is None
    shown = provider.to_dict()
    assert shown["surfaces"] == ["partner_portal"] and shown["disabled_at"] is None


@pytest.mark.parametrize("change", [
    {"provider_id": "Portal"}, {"provider_id": "a" * 41}, {"issuer": ""}, {"issuer": "x" * 201},
    {"audiences": []}, {"audiences": [str(n) for n in range(6)]}, {"audience_claim": "scope"},
    {"project_id": ""}, {"surfaces": []}, {"surfaces": [f"s{n}" for n in range(6)]}, {"surfaces": ["Bad Id"]},
    {"max_token_seconds": 59}, {"max_token_seconds": 86_401}, {"max_token_seconds": "soon"},
    {"name_claim": "a claim"}, {"daily_limit_usd": -1}, {"monthly_limit_usd": "lots"},
    {"origins": [f"https://a{n}.example" for n in range(11)]}, {"origins": ["http://portal.acme.example"]},
    {"origins": ["https://portal.acme.example/app"]}, {"jwks_url": "http://login.acme.example/jwks.json"},
])
def test_a_field_that_breaks_a_rule_is_refused(change: dict) -> None:
    with pytest.raises(IdentityProviderInvalid):
        provider_from_fields("acme", {**FIELDS, **change})


def test_keys_come_from_an_endpoint_or_are_stored_never_both_or_neither() -> None:
    _private, jwk = signing_key()
    with pytest.raises(IdentityProviderInvalid, match="one of the two"):
        provider_from_fields("acme", {**FIELDS, "public_keys": [jwk]})
    with pytest.raises(IdentityProviderInvalid, match="one of the two"):
        provider_from_fields("acme", {**FIELDS, "jwks_url": ""})
    stored = provider_from_fields("acme", {**FIELDS, "jwks_url": "", "public_keys": [jwk]})
    assert stored.public_keys == (jwk,) and stored.jwks_url == ""
    with pytest.raises(IdentityProviderInvalid):
        provider_from_fields("acme", {**FIELDS, "jwks_url": "", "public_keys": [jwk] * 6})


def test_a_stored_key_is_a_public_rsa_p256_or_ed25519_key() -> None:
    for kind in ("EdDSA", "ES256", "RS256"):
        _private, jwk = signing_key(kind)
        assert public_key_refusal(jwk) is None, kind
    _private, jwk = signing_key()
    assert public_key_refusal({**jwk, "d": "c2VjcmV0"})  # a private key
    assert public_key_refusal({"kty": "oct", "k": "c2VjcmV0"})
    assert public_key_refusal({"kty": "EC", "crv": "P-384", "x": "AA", "y": "AA"})
    assert public_key_refusal("not a key")


def test_an_origin_is_https_or_localhost_with_no_path() -> None:
    assert origin_refusal("https://portal.acme.example") is None
    assert origin_refusal("http://localhost:5173") is None
    for bad in ("http://portal.acme.example", "https://portal.acme.example/", "https://*.acme.example", "null",
                "portal.acme.example"):
        assert origin_refusal(bad), bad


def test_reads_are_cached_and_a_failed_read_is_not_an_empty_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    record = install(a_provider(), a_provider(provider_id="other", issuer="https://other.example",
                                                           disabled_at="2026-12-07T12:00:00+00:00"))
    assert [p.provider_id for p in tenant_providers("ACME")] == ["other", "portal"]
    assert tenant_provider("acme", "portal").issuer == ISSUER and tenant_provider("acme", "none") is None
    assert provider_for_issuer("acme", ISSUER).provider_id == "portal"
    assert provider_for_issuer("acme", ISSUER + "/") is None  # exact
    assert record.reads == 1  # one read served them all
    forget_providers("acme")
    record.fail = RuntimeError("catalog down")
    with pytest.raises(RuntimeError):
        tenant_providers("acme")


def test_origins_are_every_enabled_providers_and_survive_a_failed_read(monkeypatch: pytest.MonkeyPatch) -> None:
    record = install(a_provider(), a_provider(provider_id="off", issuer="https://off.example",
                                                           origins=["https://off.example"],
                                                           disabled_at="2026-12-07T12:00:00+00:00"))
    assert cached_origins() is None
    assert allowed_origins() == frozenset({ORIGIN})
    assert cached_origins() == frozenset({ORIGIN})
    record.fail = RuntimeError("catalog down")
    # Past the cache's life the read fails: the last answer stands, nothing wider.
    monkeypatch.setattr(identity_providers, "_origins_cache", (float("-inf"), frozenset({ORIGIN})))
    assert allowed_origins() == frozenset({ORIGIN})


def test_a_providers_person_is_named_by_provider_and_subject() -> None:
    principal_id = provider_principal_id("portal", "auth0|user:17")
    assert principal_id == "idp:portal:auth0|user:17"
    assert provider_id_of(principal_id) == "portal"
    for other in ("user-1", "idp:", "idp:portal", "idp::x", "service-account:ci", None):
        assert provider_id_of(other) is None
    assert principal_provider(SimpleNamespace(id=principal_id, claims={"provider": "portal"})) == "portal"
    # A claim alone, on anyone else's id, names no provider.
    assert principal_provider(SimpleNamespace(id="user-1", claims={"provider": "portal"})) is None
    assert principal_provider(SimpleNamespace(id=principal_id, claims={})) is None


class _Cursor:
    """A cursor that answers each query from a list, in order, and keeps what was run."""

    def __init__(self, answers: list) -> None:
        self.answers, self.ran = list(answers), []
        self.connection = SimpleNamespace(transaction=lambda: self, closed=False, broken=False, close=lambda: None,
                                          cursor=lambda: self)

    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.ran.append(sql)

    def fetchone(self):
        return self.answers.pop(0)

    def fetchall(self):
        return self.answers.pop(0)


def _postgres_record(answers: list):
    """The Postgres record on the real pool (and its error handling) with a scripted cursor."""
    from motet.core.records.postgres import PostgresPool

    cursor = _Cursor(answers)
    pool = PostgresPool("postgresql://unused", name="catalog")
    pool._connect = lambda: cursor.connection  # type: ignore[method-assign]
    return identity_providers.PostgresIdentityProviderRecord(pool), cursor


@pytest.mark.parametrize("existing, words", [
    ([("portal", "https://other.example")], "already has a provider 'portal'"),
    ([("other", ISSUER)], "for that issuer"),
    ([(f"p{n}", f"https://p{n}.example") for n in range(10)], "at most 10"),
])
def test_a_create_the_record_refuses_is_a_conflict_not_a_failed_read(existing: list, words: str) -> None:
    record, cursor = _postgres_record([(1,), existing])
    with pytest.raises(identity_providers.IdentityProviderConflict, match=words):
        record.create(a_provider(), actor="admin-1")
    assert not any("INSERT" in sql for sql in cursor.ran)


def test_a_create_for_no_organization_and_an_update_onto_a_taken_issuer_are_refusals() -> None:
    record, _ = _postgres_record([None])
    with pytest.raises(identity_providers.IdentityProviderInvalid, match="no organization"):
        record.create(a_provider(), actor="admin-1")
    record, cursor = _postgres_record([(1,)])
    with pytest.raises(identity_providers.IdentityProviderConflict, match="for that issuer"):
        record.update(a_provider())
    assert not any("UPDATE catalog.identity_providers" in sql for sql in cursor.ran)
