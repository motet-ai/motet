"""
Motet - An organization's identity providers: verifying a token

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Turns a token one of an organization's identity providers signed into
    the person it names. The API's authentication calls
    ``provider_principal`` for a bearer JWT whose issuer is not the
    stack's own sign-in:

    1. ``unverified_issuer`` reads ``iss``, the one thing read from a token
       before it is verified, to choose whose keys verify it.
    2. The request's organization (``X-Motet-Organization``) must have an
       enabled provider with exactly that issuer.
    3. The token is verified with that provider's keys: an asymmetric
       algorithm only (``ALGORITHMS_BY_KEY_TYPE``), ``exp`` / ``iat`` /
       ``nbf``, a lifetime of at most the provider's ``max_token_seconds``,
       one of its audiences in its audience claim, and a subject of
       ``SUBJECT_PATTERN``.

    The person is ``idp:{provider_id}:{sub}`` in that organization, in the
    provider's project, holding the ``limited`` role. No role, tenant or
    project is read from the token.

    ``ProviderKeys`` holds each provider's keys per process: a pasted set
    as given, or a ``jwks_url`` fetched over ``https`` from public
    addresses only, cached for ``KEY_CACHE_SECONDS``, refetched for an
    unknown key id at most every ``KEY_REFETCH_SECONDS``, and served stale
    for ``KEY_STALE_SECONDS`` while the endpoint fails.

Dependencies:
    - PyJWT: signature and claim verification
    - motet.core.security.identity_providers: the record
    - motet_sdk.process.egress_proxy.destination_refusal: the public-address rule

Usage:
    from motet.core.security.identity_provider_tokens import provider_principal, unverified_issuer

    issuer = unverified_issuer(token)
    if issuer and issuer != stack_issuer:
        principal = provider_principal(token, issuer, tenant_id="acme")   # raises TokenRefused

Notes:
    - ``TokenRefused.counted`` says whether the failure is a guessed or
      forged credential (counted by the failed-authentication limiter) or
      not (an expired token, a key endpoint that cannot be reached).
    - ``provider_sign_in`` also returns the token's ``iat``: the API checks
      it against the moment before which the person's tokens are refused
      (``motet.core.security.principal_cutoffs``).
    - The key fetch connects to an address it checked and verifies TLS
      for the host's name, so a name that resolves elsewhere between the
      check and the connect is never dialled. It follows no redirect and
      reads at most ``KEY_FETCH_MAX_BYTES``.
    - The principal's claims hold ``provider`` and the display name only;
      the token and its other claims are neither kept nor logged.
"""

from __future__ import annotations

import http.client
import json
import re
import socket
import ssl
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import structlog

from motet.core.security.identity_providers import (
    NO_NAME_CLAIM, IdentityProvider, provider_for_issuer,
)
from motet.core.security.provider_principals import (  # noqa: F401  (re-exported: one place to import from)
    PRINCIPAL_PREFIX, PROVIDER_CLAIM, principal_provider, provider_principal_id,
)
from motet.core.security.role_permissions import LIMITED_ROLE
from motet.core.types import Principal
from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

SUBJECT_PATTERN = re.compile(r"^[A-Za-z0-9._@+|=:~-]{1,128}$")
ALGORITHMS_BY_KEY_TYPE = {"RSA": ("RS256", "PS256"), "EC": ("ES256",), "OKP": ("EdDSA",)}
KEY_CACHE_SECONDS = 600.0
KEY_REFETCH_SECONDS = 60.0
KEY_STALE_SECONDS = 3600.0
KEY_FETCH_TIMEOUT_SECONDS = 3.0
KEY_FETCH_MAX_BYTES = 65_536
NAME_MAX_CHARS = 200
OPENID_CONFIGURATION_PATH = "/.well-known/openid-configuration"


class TokenRefused(Exception):
    """A provider's token was not accepted: the HTTP status, the detail a caller reads, and whether it counts."""

    def __init__(self, status: int, detail: str, *, counted: bool = True, reason: str = "") -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.counted = counted
        self.reason = reason or detail


class KeysUnavailable(Exception):
    """A provider's key endpoint could not be read; the message says why."""


def unverified_issuer(token: str) -> Optional[str]:
    """The ``iss`` of a JWT, read without verifying it; None when the token is not a JWT or names none.

    Used only to choose whose keys verify the token.
    """
    import jwt

    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except (jwt.PyJWTError, ValueError, TypeError):
        return None
    issuer = claims.get("iss") if isinstance(claims, dict) else None
    return issuer if isinstance(issuer, str) and issuer else None


def _fetch_public_json(url: str, *, resolve: Callable[..., Any] = socket.getaddrinfo) -> Any:
    """GET ``url`` (``https``, public addresses only, no redirect, a bounded body) and parse its JSON."""
    from motet_sdk.process.egress_proxy import destination_refusal

    parts = urlsplit(url)
    host, port = parts.hostname or "", parts.port or 443
    if parts.scheme != "https" or not host:
        raise KeysUnavailable("the key endpoint must be an https URL")
    refusal, addresses = destination_refusal(host, port, resolve=resolve)
    if refusal or not addresses:
        raise KeysUnavailable(refusal or f"{host!r} does not resolve")
    context = ssl.create_default_context()
    connection = http.client.HTTPSConnection(host, port, timeout=KEY_FETCH_TIMEOUT_SECONDS, context=context)
    try:
        # Connect to the checked address; TLS still verifies the host's name.
        raw = socket.create_connection((str(addresses[0]), port), timeout=KEY_FETCH_TIMEOUT_SECONDS)
        connection.sock = context.wrap_socket(raw, server_hostname=host)
        path = parts.path or "/"
        connection.request("GET", f"{path}?{parts.query}" if parts.query else path,
                           headers={"Accept": "application/json", "User-Agent": "motet-identity-providers"})
        response = connection.getresponse()
        if response.status != 200:
            raise KeysUnavailable(f"the key endpoint answered {response.status}")
        body = response.read(KEY_FETCH_MAX_BYTES + 1)
        if len(body) > KEY_FETCH_MAX_BYTES:
            raise KeysUnavailable(f"the key endpoint's answer is over {KEY_FETCH_MAX_BYTES} bytes")
        return json.loads(body)
    except KeysUnavailable:
        raise
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise KeysUnavailable(f"the key endpoint could not be read ({type(exc).__name__}: {exc})") from exc
    finally:
        connection.close()


def _usable_keys(document: Any) -> Tuple[Dict[str, Any], ...]:
    from motet.core.security.identity_providers import public_key_refusal

    keys = document.get("keys") if isinstance(document, dict) else None
    if not isinstance(keys, list):
        raise KeysUnavailable("the key endpoint's answer holds no key set")
    usable = tuple(key for key in keys
                   if isinstance(key, dict) and key.get("use", "sig") == "sig" and public_key_refusal(key) is None)
    if not usable:
        raise KeysUnavailable("the key endpoint's key set holds no RSA, P-256 or Ed25519 signing key")
    return usable


def fetch_keys(jwks_url: str) -> Tuple[Dict[str, Any], ...]:
    """The signing keys a provider's key endpoint serves; ``KeysUnavailable`` when it cannot be read."""
    return _usable_keys(_fetch_public_json(jwks_url))


def discover_jwks_url(issuer: str) -> str:
    """The ``jwks_uri`` an issuer's OpenID configuration names; ``KeysUnavailable`` when there is none."""
    document = _fetch_public_json(issuer.rstrip("/") + OPENID_CONFIGURATION_PATH)
    url = document.get("jwks_uri") if isinstance(document, dict) else None
    if not isinstance(url, str) or not url:
        raise KeysUnavailable("the issuer's OpenID configuration names no jwks_uri")
    return url


@dataclass
class _Held:
    keys: Tuple[Dict[str, Any], ...]
    fetched: float       # when these keys were read
    tried: float         # when the endpoint was last asked
    jwks_url: str


class ProviderKeys:
    """Each provider's signing keys in this process."""

    def __init__(self, fetch: Callable[[str], Tuple[Dict[str, Any], ...]] = fetch_keys,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._fetch = fetch
        self._clock = clock
        self._held: Dict[Tuple[str, str], _Held] = {}
        self._lock = WorkerLock()

    def _refresh(self, provider: IdentityProvider, held: Optional[_Held]) -> _Held:
        now = self._clock()
        try:
            fresh = _Held(self._fetch(provider.jwks_url), now, now, provider.jwks_url)
        except KeysUnavailable as exc:
            logger.warning("identity_provider_keys_fetch_failed", tenant_id=provider.tenant_id,
                           provider_id=provider.provider_id, error=str(exc))
            # Nothing held yet: remember the try, so a failing endpoint is asked once a minute, not per request.
            fresh = _Held(held.keys if held else (), held.fetched if held else float("-inf"), now,
                          provider.jwks_url)
        with self._lock:
            self._held[(provider.tenant_id, provider.provider_id)] = fresh
        return fresh

    def keys(self, provider: IdentityProvider, key_id: Optional[str] = None) -> Tuple[Dict[str, Any], ...]:
        """The provider's keys; ``KeysUnavailable`` when none are held and none can be read.

        ``key_id`` is the token's: a key id the held set lacks asks the
        endpoint again. The endpoint is asked at most every
        ``KEY_REFETCH_SECONDS`` whatever the reason.
        """
        if provider.public_keys:
            return provider.public_keys
        held = self._held.get((provider.tenant_id, provider.provider_id))
        if held is not None and held.jwks_url != provider.jwks_url:
            held = None
        now = self._clock()
        if held is None:
            held = self._refresh(provider, None)
        else:
            unknown = bool(key_id) and all(key.get("kid") != key_id for key in held.keys)
            if (unknown or now - held.fetched > KEY_CACHE_SECONDS) and now - held.tried > KEY_REFETCH_SECONDS:
                held = self._refresh(provider, held)
        if not held.keys or now - held.fetched > KEY_STALE_SECONDS:
            raise KeysUnavailable("this identity provider's keys cannot be read")
        return held.keys

    def forget(self) -> None:
        with self._lock:
            self._held.clear()


provider_keys = ProviderKeys()


def _signing_key(keys: Tuple[Dict[str, Any], ...], key_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if key_id:
        return next((key for key in keys if key.get("kid") == key_id), None)
    return keys[0] if len(keys) == 1 else None


def _audiences(claims: Dict[str, Any], claim: str) -> List[str]:
    value = claims.get(claim)
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value] if isinstance(value, (list, tuple)) else []


def verify_provider_token(token: str, provider: IdentityProvider, *, leeway: int = 0,
                          keys: Optional[ProviderKeys] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """The verified claims of ``token`` for ``provider``; ``TokenRefused`` otherwise.

    An expired token that verifies in every other way is refused 401
    ``token expired`` and not counted, as an expired sign-in is.
    """
    import jwt
    from jwt import ExpiredSignatureError, InvalidTokenError, PyJWK
    from jwt.types import Options

    invalid = TokenRefused(401, "invalid token", reason="identity_provider_token_invalid")
    try:
        header = jwt.get_unverified_header(token)
    except InvalidTokenError:
        raise invalid from None
    try:
        key = _signing_key((keys or provider_keys).keys(provider, header.get("kid")), header.get("kid"))
    except KeysUnavailable as exc:
        raise TokenRefused(503, "This identity provider's keys cannot be read; try again", counted=False,
                           reason="identity_provider_keys_unavailable") from exc
    algorithms = ALGORITHMS_BY_KEY_TYPE.get(str((key or {}).get("kty")), ())
    if key is None or header.get("alg") not in algorithms:
        raise invalid
    options: Options = {"require": ["exp", "iat", "sub"], "verify_aud": False}
    public_key = PyJWK.from_dict(key, algorithm=header["alg"]).key
    try:
        claims = jwt.decode(token, key=public_key, algorithms=list(algorithms), issuer=provider.issuer,
                            leeway=leeway, options=options)
    except ExpiredSignatureError:
        try:
            claims = jwt.decode(token, key=public_key, algorithms=list(algorithms), issuer=provider.issuer,
                                leeway=leeway, options={**options, "verify_exp": False})
        except InvalidTokenError:
            raise invalid from None
        _require_claims(claims, provider, invalid)
        raise TokenRefused(401, "token expired", counted=False, reason="identity_provider_token_expired") from None
    except InvalidTokenError:
        raise invalid from None
    _require_claims(claims, provider, invalid)
    return dict(claims)


def _require_claims(claims: Dict[str, Any], provider: IdentityProvider, invalid: TokenRefused) -> None:
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, (int, float)) or not isinstance(iat, (int, float)) or isinstance(exp, bool):
        raise invalid
    if exp - iat > provider.max_token_seconds:
        raise TokenRefused(401, "invalid token", reason="identity_provider_token_lives_too_long")
    if not set(_audiences(claims, provider.audience_claim)) & set(provider.audiences):
        raise TokenRefused(401, "invalid token", reason="identity_provider_token_audience")
    subject = claims.get("sub")
    if not isinstance(subject, str) or not SUBJECT_PATTERN.match(subject):
        raise TokenRefused(401, "invalid token", reason="identity_provider_token_subject")


def _display_name(claims: Dict[str, Any], provider: IdentityProvider) -> str:
    if provider.name_claim == NO_NAME_CLAIM:
        return ""
    value = claims.get(provider.name_claim)
    return " ".join(value.split())[:NAME_MAX_CHARS] if isinstance(value, str) else ""


def provider_sign_in(token: str, issuer: str, *, tenant_id: str, leeway: int = 0,
                     keys: Optional[ProviderKeys] = None) -> Tuple[Principal, IdentityProvider, float]:
    """The person ``token`` names in ``tenant_id``, the provider that vouches for them, and the token's ``iat``.

    Raises:
        TokenRefused: the organization has no enabled provider for
            ``issuer``, or the token does not verify for it.
    """
    provider = provider_for_issuer(tenant_id, issuer)
    if provider is None or not provider.enabled:
        raise TokenRefused(401, "invalid token", reason="identity_provider_unknown_issuer"
                           if provider is None else "identity_provider_disabled")
    claims = verify_provider_token(token, provider, leeway=leeway, keys=keys)
    name = _display_name(claims, provider)
    principal = Principal(
        id=provider_principal_id(provider.provider_id, claims["sub"]),
        roles=[LIMITED_ROLE],
        tenant_id=provider.tenant_id,
        project_id=provider.project_id,
        display_name=name or None,
        claims={PROVIDER_CLAIM: provider.provider_id, **({"name": name} if name else {})},
    )
    return principal, provider, float(claims["iat"])


def provider_principal(token: str, issuer: str, *, tenant_id: str, leeway: int = 0,
                       keys: Optional[ProviderKeys] = None) -> Tuple[Principal, IdentityProvider]:
    """The person ``token`` names in ``tenant_id``, and the provider that vouches for them (``provider_sign_in``)."""
    principal, provider, _issued_at = provider_sign_in(token, issuer, tenant_id=tenant_id, leeway=leeway, keys=keys)
    return principal, provider


__all__ = [
    "ALGORITHMS_BY_KEY_TYPE", "KEY_CACHE_SECONDS", "KEY_FETCH_MAX_BYTES", "KEY_REFETCH_SECONDS",
    "KEY_STALE_SECONDS", "KeysUnavailable", "PRINCIPAL_PREFIX", "PROVIDER_CLAIM", "ProviderKeys",
    "SUBJECT_PATTERN", "TokenRefused", "discover_jwks_url", "fetch_keys", "principal_provider",
    "provider_keys", "provider_principal", "provider_principal_id", "provider_sign_in", "unverified_issuer",
    "verify_provider_token",
]
