"""
Motet - Identity provider test fixtures

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    What tests of an organization's identity providers share: a signing
    key with its public JWK, a token signed with it, a provider record
    with sensible fields, an in-memory ``IdentityProviderRecord``, and an
    in-memory ``PrincipalCutoffRecord`` (who the API refuses whatever
    token they hold).

Dependencies:
    - cryptography / PyJWT: the keys and the tokens
    - motet.core.security.identity_providers: the record's interface
    - motet.core.security.principal_cutoffs: the cut-off record's interface

Usage:
    from tests.fixtures.identity_providers import MemoryProviderRecord, a_provider, signed, signing_key

    private, jwk = signing_key()
    provider = a_provider(public_keys=[jwk])
    token = signed(private, sub="user-1")

Notes:
    - ``memory_records`` (the unit tests' autouse fixture) puts a
      ``MemoryProviderRecord`` in the record's slot; ``install`` adds
      providers to it and clears the cached reads
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

import jwt
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from motet.core.security import identity_providers
from motet.core.security.identity_providers import (
    IdentityProvider, IdentityProviderConflict, IdentityProviderRecord, provider_from_fields,
)
from motet.core.security.principal_cutoffs import Cutoff, PrincipalCutoffRecord

ISSUER = "https://login.acme.example"
AUDIENCE = "acme-portal"
ORIGIN = "https://portal.acme.example"
STAMP = "2026-12-07T12:00:00+00:00"


def signing_key(kind: str = "EdDSA", kid: str = "k1") -> Tuple[Any, Dict[str, Any]]:
    """A private key and its public JWK: ``EdDSA`` (Ed25519), ``ES256`` (P-256) or ``RS256`` (RSA 2048)."""
    if kind == "EdDSA":
        private: Any = ed25519.Ed25519PrivateKey.generate()
    elif kind == "ES256":
        private = ec.generate_private_key(ec.SECP256R1())
    else:
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    algorithm = jwt.get_algorithm_by_name("RS256" if kind in ("RS256", "PS256") else kind)
    public = json.loads(algorithm.to_jwk(private.public_key()))
    return private, {**public, "kid": kid}


def signed(private: Any, *, alg: str = "EdDSA", kid: Optional[str] = "k1", lifetime: int = 600,
           issued: Optional[float] = None, **claims: Any) -> str:
    """A token from ``ISSUER`` for ``AUDIENCE``, signed with ``private``; ``claims`` override (None removes)."""
    now = int(time.time() if issued is None else issued)
    body: Dict[str, Any] = {"iss": ISSUER, "aud": AUDIENCE, "sub": "user-1", "iat": now, "exp": now + lifetime,
                            **claims}
    body = {name: value for name, value in body.items() if value is not None}
    return jwt.encode(body, private, algorithm=alg, headers={"kid": kid} if kid else None)


def a_provider(**fields: Any) -> IdentityProvider:
    """A provider of ``acme`` with every required field; ``fields`` override."""
    given: Dict[str, Any] = {
        "provider_id": "portal", "issuer": ISSUER, "audiences": [AUDIENCE], "project_id": "support",
        "surfaces": ["partner_portal"], "origins": [ORIGIN],
    }
    tenant_id = fields.pop("tenant_id", "acme")
    disabled_at = fields.pop("disabled_at", "")
    given.update(fields)
    if not given.get("jwks_url") and not given.get("public_keys"):
        given["jwks_url"] = "https://login.acme.example/.well-known/jwks.json"
    return replace(provider_from_fields(tenant_id, given), disabled_at=disabled_at, created_by="admin-1",
                   created_at=STAMP, updated_at=STAMP)


class MemoryProviderRecord(IdentityProviderRecord):
    """``catalog.identity_providers`` in a dict, with the record's own conflicts."""

    def __init__(self, *providers: IdentityProvider) -> None:
        self.rows: Dict[Tuple[str, str], IdentityProvider] = {(p.tenant_id, p.provider_id): p for p in providers}
        self.reads = 0
        self.fail: Optional[Exception] = None

    def providers(self, tenant_id: str) -> List[IdentityProvider]:
        self.reads += 1
        if self.fail is not None:
            raise self.fail
        return sorted((p for p in self.rows.values() if p.tenant_id == tenant_id), key=lambda p: p.provider_id)

    def create(self, provider: IdentityProvider, *, actor: str) -> IdentityProvider:
        existing = [p for p in self.rows.values() if p.tenant_id == provider.tenant_id]
        if any(p.provider_id == provider.provider_id for p in existing):
            raise IdentityProviderConflict(f"this organization already has a provider {provider.provider_id!r}")
        if any(p.issuer == provider.issuer for p in existing):
            raise IdentityProviderConflict("this organization already has a provider for that issuer")
        if len(existing) >= identity_providers.MAX_PROVIDERS:
            raise IdentityProviderConflict("an organization has at most 10 identity providers")
        stored = replace(provider, created_by=actor, created_at=STAMP, updated_at=STAMP)
        self.rows[(provider.tenant_id, provider.provider_id)] = stored
        return stored

    def update(self, provider: IdentityProvider) -> Optional[IdentityProvider]:
        key = (provider.tenant_id, provider.provider_id)
        if key not in self.rows:
            return None
        if any(p.issuer == provider.issuer and p.provider_id != provider.provider_id
               for p in self.rows.values() if p.tenant_id == provider.tenant_id):
            raise IdentityProviderConflict("this organization already has a provider for that issuer")
        self.rows[key] = provider
        return provider

    def set_disabled(self, tenant_id: str, provider_id: str, disabled: bool) -> Optional[IdentityProvider]:
        found = self.rows.get((tenant_id, provider_id))
        if found is None:
            return None
        self.rows[(tenant_id, provider_id)] = replace(found, disabled_at=STAMP if disabled else "")
        return self.rows[(tenant_id, provider_id)]

    def delete(self, tenant_id: str, provider_id: str) -> bool:
        return self.rows.pop((tenant_id, provider_id), None) is not None

    def origins(self) -> List[str]:
        if self.fail is not None:
            raise self.fail
        return sorted({origin for p in self.rows.values() if p.enabled for origin in p.origins})


def install(*providers: IdentityProvider) -> MemoryProviderRecord:
    """Put ``providers`` in the test's in-memory record (the ``memory_records`` fixture's), with nothing cached."""
    record = identity_providers.record_slot.peek()
    assert isinstance(record, MemoryProviderRecord), "the memory_records fixture installs the record"
    for provider in providers:
        record.rows[(provider.tenant_id, provider.provider_id)] = provider
    identity_providers.forget_providers()
    return record


class MemoryCutoffRecord(PrincipalCutoffRecord):
    """``catalog.principal_cutoffs`` in a dict of ``Cutoff`` by (organization, principal)."""

    def __init__(self) -> None:
        self.rows: Dict[Tuple[str, str], Cutoff] = {}
        self.reads = 0
        self.fail: Optional[Exception] = None

    def _check(self) -> None:
        if self.fail is not None:
            raise self.fail

    def cutoff(self, tenant_id: str, principal_id: str) -> Optional[Cutoff]:
        self.reads += 1
        self._check()
        return self.rows.get((tenant_id, principal_id))

    def disable(self, tenant_id: str, principal_id: str, *, actor: str) -> None:
        self._check()
        held = self.rows.get((tenant_id, principal_id))
        self.rows[(tenant_id, principal_id)] = Cutoff(True, held.revoked_before if held else None)

    def enable(self, tenant_id: str, principal_id: str, *, actor: str) -> None:
        self._check()
        held = self.rows.get((tenant_id, principal_id))
        if held is not None and held.disabled:
            self.rows[(tenant_id, principal_id)] = Cutoff(False, time.time())

    def revoke(self, tenant_id: str, principal_id: str, *, actor: str) -> None:
        self._check()
        held = self.rows.get((tenant_id, principal_id))
        self.rows[(tenant_id, principal_id)] = Cutoff(bool(held and held.disabled), time.time())
