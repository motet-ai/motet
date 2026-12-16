"""
Motet - User grants: a signed statement of which user the work is for

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A user grant is a short-lived JWT, signed by the platform with Ed25519,
    that names the tenant and principal a piece of work runs for and the
    root command it belongs to. It travels with the work (in the encrypted
    command payload) so a hop that runs code Motet did not write can be
    checked against it: the vault's credential resolve, and command
    acceptance on seats. Verifiers hold public keys only and cannot mint.

    This module is the format: the redacted token type, the signing key
    ring and its public JWKS, minting, verification and the helpers the
    invoker needs (seconds left before refresh, the lease hash a narrowed
    grant is bound to).

Dependencies:
    - PyJWT with cryptography: EdDSA (Ed25519) signing and verification
    - hashlib: the lease hash for the ``cnf`` claim (same digest as the seat registry's)

Usage:
    from motet.core.security.user_grants import GrantKeyRing, mint_user_grant, verify_user_grant

    ring = GrantKeyRing.generate()
    grant = mint_user_grant(ring, tenant_id="acme", principal_id="u1", root="cmd-1", roles=["user"])
    claims = verify_user_grant(grant, ring.jwks(), tenant_id="acme", principal_id="u1", root="cmd-1")

Notes:
    - ``runas`` marks a bundle's service-principal work (``run_as``): the
      platform mints it for a handler or a bundle's namespace schedule, and
      every re-mint keeps it. It is what lets that work use an organization
      entry shared with its principal; nothing a caller sends adds it.
    - ``maker`` names who made the work when that is not the grant's
      principal (a schedule a platform admin made for another person): the
      platform mints it for that schedule's fires, every re-mint keeps it,
      and the Lockbox answers such work ``not_a_person`` for the
      principal's entries.
    - Algorithm pinned to EdDSA; a token with any other ``alg`` or an
      unknown ``kid`` is refused. Audience is internal-only, so no external
      client accepts a grant and a grant never accepts an external token.
    - Verification allows 120 s of clock skew: guests restore from
      snapshots and set their clock on wake.
    - ``UserGrantToken`` and the unverified claim reads live in
      ``user_grant_token`` (standard library only) so every process can carry
      grants; this module signs and verifies and needs PyJWT.
    - A live grant is never persisted: schedules and suspend journals keep
      the principal and root and mint again.
    - ``root_iat`` is when the first grant of a chain was minted: a root
      command's own mint sets it, and every re-mint of the same claims (a
      refresh, an exchange, a re-bind) carries it. ``chain_too_old`` holds a
      chain to ``GRANT_CHAIN_MAX_SECONDS`` (a day) from it, so a seat that
      keeps exchanging a grant cannot keep it alive past that. A resume
      re-mint, which a live suspend journal authorizes, restarts that clock.
      A grant minted without it counts from its own ``iat``.
    - ``chain`` is the jti of a chain's first grant, kept by every re-mint
      (a resume's included): revoking that jti refuses the whole chain, so
      a grant kept fresh by exchanges stops with the one an admin revoked.
"""

from __future__ import annotations

import base64
import hashlib
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from jwt.algorithms import OKPAlgorithm

from motet.core.security.user_grant_token import (
    GRANT_REFRESH_BEFORE_SECONDS,
    UserGrantError,
    UserGrantToken,
    needs_refresh,
    raw_grant,
    seconds_left,
    unverified_claims,
)

GRANT_ALGORITHM = "EdDSA"
GRANT_AUDIENCE = "motet-internal-user-grant"
GRANT_ISSUER = "motet-platform"
GRANT_TTL_SECONDS = 15 * 60
GRANT_LEEWAY_SECONDS = 120
#: The longest a chain of re-mints may run from its first grant (``root_iat``) before a refresh is refused.
GRANT_CHAIN_MAX_SECONDS = 24 * 3600


@dataclass(frozen=True)
class UserGrantClaims:
    """What a verified grant says."""

    tenant_id: str
    principal_id: str
    root: str
    jti: str
    issued_at: int
    expires_at: int
    roles: List[str] = field(default_factory=list)
    bundle: Optional[str] = None
    service: bool = False
    cnf: Optional[str] = None
    #: The bundle whose service-principal work this is (a schedule or event handler it runs as its ``run_as``).
    run_as: Optional[str] = None
    #: Who made the work when that is not ``principal_id``: a schedule a platform admin made for this person
    #: (``maker``). Such work is refused the person's Lockbox entries, as work with no person is.
    maker: Optional[str] = None
    #: When the first grant of this chain was minted (``root_iat``); its own ``iat`` for a grant without one.
    root_issued_at: int = 0
    #: The ``jti`` of the first grant of this chain (``chain``); its own ``jti`` for a grant without one. Revoking
    #: that jti refuses every grant of the chain.
    chain: str = ""


def lease_confirmation(lease_token: str) -> str:
    """The ``cnf`` value binding a narrowed grant to one seat's vault lease: the seat registry's lease hash."""
    from motet.core.distributed.seats.registry import lease_hash

    return lease_hash(lease_token)


def _kid(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()[:12]).rstrip(b"=").decode("ascii")


@dataclass
class GrantKeyRing:
    """The signing key (API only) and every public key a verifier should accept (current plus overlap)."""

    signing_key: Optional[Ed25519PrivateKey]
    kid: str
    public_keys: Dict[str, Ed25519PublicKey]

    @classmethod
    def generate(cls) -> "GrantKeyRing":
        key = Ed25519PrivateKey.generate()
        kid = _kid(key.public_key())
        return cls(signing_key=key, kid=kid, public_keys={kid: key.public_key()})

    @classmethod
    def from_pem(cls, pem: str, previous: Sequence[Dict[str, Any]] = ()) -> "GrantKeyRing":
        """The active private key (PKCS8 PEM) plus previous public JWKs kept for the overlap window."""
        key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise UserGrantError("bad_key", "the grant signing key must be Ed25519")
        kid = _kid(key.public_key())
        ring = cls(signing_key=key, kid=kid, public_keys={kid: key.public_key()})
        for jwk in previous:
            ring.public_keys.setdefault(str(jwk["kid"]), _public_from_jwk(jwk))
        return ring

    @classmethod
    def from_jwks(cls, jwks: Dict[str, Any]) -> "GrantKeyRing":
        """A verify-only ring (a seat, the vault): public keys, no signing key."""
        keys = {str(jwk["kid"]): _public_from_jwk(jwk) for jwk in jwks.get("keys") or []}
        return cls(signing_key=None, kid="", public_keys=keys)

    def private_pem(self) -> str:
        if self.signing_key is None:
            raise UserGrantError("no_signing_key", "a verify-only ring cannot mint")
        return self.signing_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode("ascii")

    def jwks(self) -> Dict[str, Any]:
        """The public keys as a JWKS document (what seats and the vault receive)."""
        keys = []
        for kid, public in sorted(self.public_keys.items()):
            jwk = OKPAlgorithm.to_jwk(public, as_dict=True)
            jwk.update(kid=kid, alg=GRANT_ALGORITHM, use="sig")
            keys.append(jwk)
        return {"keys": keys}


def _public_from_jwk(jwk: Dict[str, Any]) -> Ed25519PublicKey:
    key = OKPAlgorithm.from_jwk({k: v for k, v in jwk.items() if k in ("kty", "crv", "x")})
    if not isinstance(key, Ed25519PublicKey):
        raise UserGrantError("bad_key", f"jwk {jwk.get('kid')!r} is not an Ed25519 public key")
    return key


def mint_user_grant(
    ring: GrantKeyRing,
    *,
    tenant_id: str,
    principal_id: str,
    root: str,
    roles: Iterable[str] = (),
    bundle: Optional[str] = None,
    service: bool = False,
    cnf: Optional[str] = None,
    run_as: Optional[str] = None,
    maker: Optional[str] = None,
    ttl_seconds: int = GRANT_TTL_SECONDS,
    now: Optional[float] = None,
    root_issued_at: Optional[int] = None,
    chain: Optional[str] = None,
) -> UserGrantToken:
    """Sign a grant for (tenant, principal, root). Only the API's ring has a signing key.

    ``root_issued_at`` and ``chain`` are the chain's first mint and its jti, for a re-mint of the same claims; a
    first mint leaves them out.
    """
    if ring.signing_key is None:
        raise UserGrantError("no_signing_key", "a verify-only ring cannot mint")
    if not (tenant_id and principal_id and root):
        raise UserGrantError("incomplete", "a grant needs a tenant, a principal and a root command")
    issued = int(time.time() if now is None else now)
    jti = uuid.uuid4().hex
    claims: Dict[str, Any] = {
        "iss": GRANT_ISSUER,
        "aud": GRANT_AUDIENCE,
        "tid": tenant_id,
        "sub": principal_id,
        "root": root,
        "jti": jti,
        "chain": chain or jti,
        "iat": issued,
        "root_iat": int(root_issued_at) if root_issued_at else issued,
        "exp": issued + int(ttl_seconds),
        "roles": sorted(set(roles)),
    }
    if bundle:
        claims["bundle"] = bundle
    if service:
        claims["svc"] = True
    if cnf:
        claims["cnf"] = cnf
    if run_as:
        # The platform marks a bundle's service-principal work; nothing a caller sends can add it.
        claims["runas"] = run_as
    if maker:
        # The platform marks work someone else made for this principal; nothing a caller sends can add or drop it.
        claims["maker"] = maker
    token = jwt.encode(claims, ring.signing_key, algorithm=GRANT_ALGORITHM, headers={"kid": ring.kid})
    return UserGrantToken(token)


def verify_user_grant(
    token: Any,
    jwks: Dict[str, Any],
    *,
    tenant_id: Optional[str] = None,
    principal_id: Optional[str] = None,
    root: Optional[str] = None,
    bundle: Optional[str] = None,
    cnf: Optional[str] = None,
    now: Optional[float] = None,
    allow_expired: bool = False,
) -> UserGrantClaims:
    """Verify signature, audience, issuer and expiry, then each claim the caller names; raise ``UserGrantError``.

    ``allow_expired`` skips only the expiry check: for a resume re-mint, where
    a live suspend journal for the grant's command stands in for freshness.
    """
    raw = raw_grant(token)
    try:
        header = jwt.get_unverified_header(raw)
    except jwt.PyJWTError as exc:
        raise UserGrantError("malformed", str(exc)) from exc
    if header.get("alg") != GRANT_ALGORITHM:
        raise UserGrantError("bad_alg", str(header.get("alg")))
    ring = GrantKeyRing.from_jwks(jwks)
    public = ring.public_keys.get(str(header.get("kid") or ""))
    if public is None:
        raise UserGrantError("unknown_kid", str(header.get("kid")))
    try:
        # Signature, audience, issuer and required claims here; time below, against one clock.
        data = jwt.decode(raw, public, algorithms=[GRANT_ALGORITHM], audience=GRANT_AUDIENCE, issuer=GRANT_ISSUER,
                          options={"require": ["exp", "iat", "aud", "iss", "sub", "jti"],
                                   "verify_exp": False, "verify_iat": False})
    except jwt.PyJWTError as exc:
        raise UserGrantError("invalid", str(exc)) from exc
    moment = time.time() if now is None else float(now)
    if not allow_expired and moment > float(data["exp"]) + GRANT_LEEWAY_SECONDS:
        raise UserGrantError("expired")
    if float(data["iat"]) > moment + GRANT_LEEWAY_SECONDS:
        raise UserGrantError("not_yet_valid")
    claims = UserGrantClaims(
        tenant_id=str(data.get("tid") or ""), principal_id=str(data.get("sub") or ""), root=str(data.get("root") or ""),
        jti=str(data["jti"]), issued_at=int(data["iat"]), expires_at=int(data["exp"]),
        roles=list(data.get("roles") or []), bundle=data.get("bundle"), service=bool(data.get("svc")), cnf=data.get("cnf"),
        run_as=str(data["runas"]) if data.get("runas") else None,
        maker=str(data["maker"]) if data.get("maker") else None,
        root_issued_at=_int_or(data.get("root_iat"), int(data["iat"])),
        chain=str(data.get("chain") or data["jti"]),
    )
    for name, want, got in (("tid", tenant_id, claims.tenant_id), ("sub", principal_id, claims.principal_id),
                            ("root", root, claims.root)):
        if want is not None and want != got:
            raise UserGrantError(f"{name}_mismatch")
    if bundle is not None and claims.bundle != bundle:
        raise UserGrantError("bundle_mismatch")
    if claims.cnf is not None and claims.cnf != cnf:
        # A narrowed grant is useful only to the seat holding the lease it names.
        raise UserGrantError("cnf_mismatch")
    return claims


def _int_or(value: Any, default: int) -> int:
    try:
        return int(value) if value else default
    except (TypeError, ValueError):
        return default


def chain_too_old(claims: UserGrantClaims, *, now: Optional[float] = None) -> bool:
    """Whether a grant's chain began more than ``GRANT_CHAIN_MAX_SECONDS`` ago, so it is not refreshed again."""
    moment = time.time() if now is None else float(now)
    return moment - float(claims.root_issued_at or claims.issued_at) > GRANT_CHAIN_MAX_SECONDS


__all__ = [
    "GRANT_CHAIN_MAX_SECONDS", "chain_too_old", "GRANT_ALGORITHM", "GRANT_AUDIENCE", "GRANT_ISSUER", "GRANT_TTL_SECONDS", "GRANT_LEEWAY_SECONDS",
    "GRANT_REFRESH_BEFORE_SECONDS", "GrantKeyRing", "UserGrantClaims", "UserGrantError", "UserGrantToken",
    "lease_confirmation", "mint_user_grant", "needs_refresh", "seconds_left", "unverified_claims", "verify_user_grant",
]
