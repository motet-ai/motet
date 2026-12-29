"""
Motet - An organization's identity providers: the record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    An organization names the identity providers whose tokens it trusts:
    the sign-in an application already has (Auth0, Clerk, Firebase,
    Cognito, its own), or a key pair its backend signs with. A token one
    of them signed, for one of the provider's audiences, authenticates a
    person of the organization (``motet.core.security.identity_provider_tokens``).

    This module is the record (``catalog.identity_providers``, one row per
    provider, at most ``MAX_PROVIDERS`` in an organization), the shape
    rules every write passes (``provider_from_fields``), and the reads the
    API's authentication makes through a per-process cache:
    ``tenant_providers`` for ``RECORD_CACHE_SECONDS`` and
    ``allowed_origins`` (every enabled provider's origins on the stack,
    for CORS preflights, which carry no token) for
    ``ORIGIN_CACHE_SECONDS``.

Dependencies:
    - motet.core.records: the catalog pool
    - motet.core.security.endpoint_urls: the shape of a key endpoint's URL
    - PyJWT: parsing a pasted public key

Usage:
    from motet.core.security.identity_providers import (
        get_identity_provider_record, provider_from_fields, tenant_providers,
    )

    provider = provider_from_fields("acme", {
        "provider_id": "auth0", "issuer": "https://acme.eu.auth0.com/",
        "jwks_url": "https://acme.eu.auth0.com/.well-known/jwks.json",
        "audiences": ["https://api.acme.example"], "project_id": "portal",
        "surfaces": ["partner_portal"], "origins": ["https://app.acme.example"],
    })
    get_identity_provider_record().create(provider, actor="admin@acme")
    for provider in tenant_providers("acme"):
        ...

Notes:
    - Only a process that holds the catalog login reads the record: the
      API and the platform worker. Nothing here is projected to a tenant's
      Valkey.
    - A provider's people all hold the ``limited`` role
      (``motet.core.security.role_permissions``): they work in the
      provider's ``project_id`` and chat on its ``surfaces``.
    - Whether the project and the surfaces exist is the caller's check
      (the API route), since it needs the tenant's catalogs; this module
      checks shape only.
    - A pasted key set holds public keys only; a key with a private
      member is refused.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, replace
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Tuple, TypeVar, Union
from urllib.parse import urlsplit

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.records.catalog import CatalogTable
from motet.core.records.slot import RecordSlot
from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

TABLE = "catalog.identity_providers"
MAX_PROVIDERS = 10
MAX_AUDIENCES = 5
MAX_PUBLIC_KEYS = 5
MAX_ORIGINS = 10
MAX_SURFACES = 5
MIN_TOKEN_SECONDS = 60
MAX_TOKEN_SECONDS = 86_400
DEFAULT_TOKEN_SECONDS = 3_600
AUDIENCE_CLAIMS = ("aud", "azp", "client_id")
DEFAULT_NAME_CLAIM = "name"
NO_NAME_CLAIM = "none"
RECORD_CACHE_SECONDS = 5.0
ORIGIN_CACHE_SECONDS = 30.0

PROVIDER_ID_PATTERN = re.compile(r"^[a-z0-9-]{1,40}$")
_PROJECT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SURFACE_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
_CLAIM_NAME = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")
_LOCAL_HOSTS = ("localhost", "127.0.0.1")
_ORIGIN_HOST = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_PRIVATE_KEY_MEMBERS = frozenset({"d", "p", "q", "dp", "dq", "qi", "k", "oth"})
_KEY_TYPES = {"RSA": None, "EC": "P-256", "OKP": "Ed25519"}
_MIN_RSA_BITS = 2048


class IdentityProviderInvalid(ValueError):
    """A provider's fields break a shape rule; the message says which."""


class IdentityProviderConflict(Exception):
    """The organization already has that provider id or issuer, or ``MAX_PROVIDERS`` providers."""


@dataclass(frozen=True)
class IdentityProvider:
    """One identity provider an organization trusts."""

    tenant_id: str
    provider_id: str
    issuer: str
    audiences: Tuple[str, ...]
    project_id: str
    surfaces: Tuple[str, ...]
    jwks_url: str = ""
    public_keys: Tuple[Dict[str, Any], ...] = ()
    audience_claim: str = "aud"
    origins: Tuple[str, ...] = ()
    max_token_seconds: int = DEFAULT_TOKEN_SECONDS
    name_claim: str = DEFAULT_NAME_CLAIM
    daily_limit_usd: Optional[float] = None
    monthly_limit_usd: Optional[float] = None
    disabled_at: str = ""
    created_by: str = ""
    created_at: str = ""
    updated_at: str = ""

    @property
    def enabled(self) -> bool:
        return not self.disabled_at

    def record_json(self) -> str:
        """The JSON column: every field that is not a column of its own."""
        fields = asdict(self)
        for column in ("tenant_id", "provider_id", "issuer", "disabled_at", "created_by", "created_at", "updated_at"):
            fields.pop(column)
        return json.dumps(fields, sort_keys=True)

    def to_dict(self) -> Dict[str, Any]:
        """The record as the API returns it."""
        fields = asdict(self)
        for name in ("audiences", "surfaces", "origins", "public_keys"):
            fields[name] = list(fields[name])
        fields["disabled_at"] = self.disabled_at or None
        return fields


def _text(value: Any, name: str, *, max_chars: int) -> str:
    text = str(value if value is not None else "").strip()
    if not text or len(text) > max_chars or any(ch.isspace() or ord(ch) < 0x20 for ch in text):
        raise IdentityProviderInvalid(f"{name} must be 1 to {max_chars} characters with no spaces")
    return text


def _texts(value: Any, name: str, *, low: int, high: int, max_chars: int = 200) -> Tuple[str, ...]:
    if value is None:
        value = []
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise IdentityProviderInvalid(f"{name} must be a list")
    items = tuple(dict.fromkeys(_text(item, f"each of {name}", max_chars=max_chars) for item in value))
    if not low <= len(items) <= high:
        raise IdentityProviderInvalid(f"{name} must hold {low} to {high} values")
    return items


def origin_refusal(origin: str) -> Optional[str]:
    """Why a browser origin is refused, or None: ``https://host[:port]``, or ``http`` on localhost with a port."""
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError:
        return "is not an origin"
    host = parts.hostname or ""
    if not host or parts.path or parts.query or parts.fragment or parts.username or parts.password:
        return "must be a scheme, a host and an optional port, with nothing after"
    if not _ORIGIN_HOST.match(host.lower()):
        return "must name one host (no wildcard)"
    if parts.scheme == "https":
        return None
    if parts.scheme == "http" and host in _LOCAL_HOSTS and port:
        return None
    return "must use https (http only for localhost or 127.0.0.1 with a port)"


def _origins(value: Any) -> Tuple[str, ...]:
    origins = _texts(value, "origins", low=0, high=MAX_ORIGINS)
    cleaned = []
    for origin in origins:
        text = origin.lower()
        why = origin_refusal(text)
        if why:
            raise IdentityProviderInvalid(f"origin {origin!r} {why}")
        cleaned.append(text)
    return tuple(dict.fromkeys(cleaned))


def public_key_refusal(key: Any) -> Optional[str]:
    """Why a pasted JWK is refused, or None: a public RSA (2048 bits or more), P-256 or Ed25519 key."""
    if not isinstance(key, dict):
        return "is not a JWK object"
    if _PRIVATE_KEY_MEMBERS & set(key):
        return "holds a private key; paste the public key only"
    kty = str(key.get("kty") or "")
    if kty not in _KEY_TYPES:
        return "must be an RSA, EC or OKP key (a shared secret cannot be used)"
    curve = _KEY_TYPES[kty]
    if curve and key.get("crv") != curve:
        return f"must use the curve {curve}"
    from jwt import PyJWK, PyJWTError

    try:
        parsed = PyJWK.from_dict(key, algorithm={"RSA": "RS256", "EC": "ES256", "OKP": "EdDSA"}[kty]).key
    except (PyJWTError, ValueError, TypeError) as exc:
        return f"does not parse ({exc})"
    if kty == "RSA" and getattr(parsed, "key_size", 0) < _MIN_RSA_BITS:
        return f"is an RSA key under {_MIN_RSA_BITS} bits"
    return None


def _public_keys(value: Any) -> Tuple[Dict[str, Any], ...]:
    if isinstance(value, dict) and isinstance(value.get("keys"), list):
        value = value["keys"]
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= MAX_PUBLIC_KEYS:
        raise IdentityProviderInvalid(f"public_keys must hold 1 to {MAX_PUBLIC_KEYS} keys")
    for index, key in enumerate(value):
        why = public_key_refusal(key)
        if why:
            raise IdentityProviderInvalid(f"public key {index + 1} {why}")
    kids = [str(key.get("kid") or "") for key in value]
    if len(value) > 1 and (not all(kids) or len(set(kids)) != len(kids)):
        raise IdentityProviderInvalid("each of several public keys needs its own kid")
    return tuple(dict(key) for key in value)


def _limit(value: Any, name: str) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise IdentityProviderInvalid(f"{name} must be a number of US dollars") from None
    if amount < 0 or amount != amount or amount == float("inf"):
        raise IdentityProviderInvalid(f"{name} must be zero (no limit) or more")
    return amount or None


def provider_from_fields(tenant_id: str, fields: Mapping[str, Any]) -> IdentityProvider:
    """The provider ``fields`` describe, every shape rule checked; ``IdentityProviderInvalid`` names the first broken."""
    from motet.core.security.endpoint_urls import endpoint_url_refusal

    provider_id = str(fields.get("provider_id") or "").strip()
    if not PROVIDER_ID_PATTERN.match(provider_id):
        raise IdentityProviderInvalid("provider_id must be 1 to 40 characters of a-z, 0-9 and '-'")
    jwks_url = str(fields.get("jwks_url") or "").strip()
    has_keys = bool(fields.get("public_keys"))
    if bool(jwks_url) == has_keys:
        raise IdentityProviderInvalid("give jwks_url or public_keys, one of the two")
    if jwks_url:
        why = endpoint_url_refusal(jwks_url, resolve=False)
        if why:
            raise IdentityProviderInvalid(f"jwks_url: {why}")
    audience_claim = str(fields.get("audience_claim") or "aud").strip()
    if audience_claim not in AUDIENCE_CLAIMS:
        raise IdentityProviderInvalid(f"audience_claim must be one of {', '.join(AUDIENCE_CLAIMS)}")
    project_id = str(fields.get("project_id") or "").strip().lower()
    if not _PROJECT_ID.match(project_id):
        raise IdentityProviderInvalid("project_id names the one project this provider's people work in")
    surfaces = _texts(fields.get("surfaces"), "surfaces", low=1, high=MAX_SURFACES, max_chars=128)
    if not all(_SURFACE_ID.match(surface) for surface in surfaces):
        raise IdentityProviderInvalid("each of surfaces must be a surface id")
    try:
        max_token_seconds = int(fields.get("max_token_seconds") or DEFAULT_TOKEN_SECONDS)
    except (TypeError, ValueError):
        raise IdentityProviderInvalid("max_token_seconds must be a whole number of seconds") from None
    if not MIN_TOKEN_SECONDS <= max_token_seconds <= MAX_TOKEN_SECONDS:
        raise IdentityProviderInvalid(f"max_token_seconds must be {MIN_TOKEN_SECONDS} to {MAX_TOKEN_SECONDS}")
    name_claim = str(fields.get("name_claim") or DEFAULT_NAME_CLAIM).strip()
    if not _CLAIM_NAME.match(name_claim):
        raise IdentityProviderInvalid("name_claim must be a claim name, or 'none'")
    return IdentityProvider(
        tenant_id=normalize_tenant_id(tenant_id),
        provider_id=provider_id,
        issuer=_text(fields.get("issuer"), "issuer", max_chars=200),
        jwks_url=jwks_url,
        public_keys=_public_keys(fields.get("public_keys")) if has_keys else (),
        audiences=_texts(fields.get("audiences"), "audiences", low=1, high=MAX_AUDIENCES),
        audience_claim=audience_claim,
        project_id=project_id,
        surfaces=surfaces,
        origins=_origins(fields.get("origins")),
        max_token_seconds=max_token_seconds,
        name_claim=name_claim,
        daily_limit_usd=_limit(fields.get("daily_limit_usd"), "daily_limit_usd"),
        monthly_limit_usd=_limit(fields.get("monthly_limit_usd"), "monthly_limit_usd"),
    )


_COLUMNS = "tenant_id, provider_id, issuer, record::text, disabled_at, created_by, created_at, updated_at"


def _stamp(value: Any) -> str:
    return value.isoformat() if value else ""


def _row(values: Tuple[Any, ...]) -> IdentityProvider:
    tenant_id, provider_id, issuer, record, disabled_at, created_by, created_at, updated_at = values
    fields = json.loads(record or "{}")
    return IdentityProvider(
        tenant_id=str(tenant_id), provider_id=str(provider_id), issuer=str(issuer),
        jwks_url=str(fields.get("jwks_url") or ""),
        public_keys=tuple(fields.get("public_keys") or ()),
        audiences=tuple(fields.get("audiences") or ()),
        audience_claim=str(fields.get("audience_claim") or "aud"),
        project_id=str(fields.get("project_id") or ""),
        surfaces=tuple(fields.get("surfaces") or ()),
        origins=tuple(fields.get("origins") or ()),
        max_token_seconds=int(fields.get("max_token_seconds") or DEFAULT_TOKEN_SECONDS),
        name_claim=str(fields.get("name_claim") or DEFAULT_NAME_CLAIM),
        daily_limit_usd=fields.get("daily_limit_usd"),
        monthly_limit_usd=fields.get("monthly_limit_usd"),
        disabled_at=_stamp(disabled_at), created_by=str(created_by or ""),
        created_at=_stamp(created_at), updated_at=_stamp(updated_at),
    )


def _limits_changed(cur: Any, tenant_id: str) -> None:
    """Move the organization's budget revision in the caller's transaction.

    A provider's spend limits are projected with the organization's budget
    (``budget_record.project_budget``), so a change here is a change there.
    """
    from motet.core.cost.budget_record import FAMILY as BUDGET_FAMILY
    from motet.core.records.catalog import bump_revision

    bump_revision(cur, BUDGET_FAMILY, tenant_id)


class IdentityProviderRecord:
    """What the identity-providers API and the API's authentication need from the record."""

    def providers(self, tenant_id: str) -> List[IdentityProvider]: raise NotImplementedError
    def create(self, provider: IdentityProvider, *, actor: str) -> IdentityProvider: raise NotImplementedError
    def update(self, provider: IdentityProvider) -> Optional[IdentityProvider]: raise NotImplementedError
    def set_disabled(self, tenant_id: str, provider_id: str, disabled: bool) -> Optional[IdentityProvider]:
        raise NotImplementedError
    def delete(self, tenant_id: str, provider_id: str) -> bool: raise NotImplementedError
    def origins(self) -> List[str]: raise NotImplementedError


T = TypeVar("T")
_Refusal = Union[IdentityProviderInvalid, IdentityProviderConflict]


def _settled(outcome: Union[T, _Refusal]) -> T:
    """What a write's transaction decided: the row, or its refusal raised here.

    The pool reports any exception out of its function as a failed read of
    the record, so a refusal is returned from the transaction (which has
    written nothing) and raised once the connection is back.
    """
    if isinstance(outcome, (IdentityProviderInvalid, IdentityProviderConflict)):
        raise outcome
    return outcome


class PostgresIdentityProviderRecord(CatalogTable, IdentityProviderRecord):
    """``catalog.identity_providers`` through the catalog login."""

    def providers(self, tenant_id: str) -> List[IdentityProvider]:
        def _fn(cur: Any) -> List[IdentityProvider]:
            cur.execute(f"SELECT {_COLUMNS} FROM {TABLE} WHERE tenant_id = %s ORDER BY provider_id", (tenant_id,))
            return [_row(values) for values in cur.fetchall()]

        return self.pool.run("identity_providers_list", _fn)

    def create(self, provider: IdentityProvider, *, actor: str) -> IdentityProvider:
        def _fn(cur: Any) -> Union[IdentityProvider, _Refusal]:
            with cur.connection.transaction():
                # The tenant's row is the lock: two creates for one organization take turns, so the count holds.
                cur.execute("SELECT 1 FROM catalog.tenants WHERE tenant_id = %s FOR UPDATE", (provider.tenant_id,))
                if cur.fetchone() is None:
                    return IdentityProviderInvalid(f"no organization {provider.tenant_id!r}")
                cur.execute(f"SELECT provider_id, issuer FROM {TABLE} WHERE tenant_id = %s", (provider.tenant_id,))
                existing = cur.fetchall()
                if any(provider_id == provider.provider_id for provider_id, _issuer in existing):
                    return IdentityProviderConflict(
                        f"this organization already has a provider {provider.provider_id!r}")
                if any(issuer == provider.issuer for _provider_id, issuer in existing):
                    return IdentityProviderConflict("this organization already has a provider for that issuer")
                if len(existing) >= MAX_PROVIDERS:
                    return IdentityProviderConflict(f"an organization has at most {MAX_PROVIDERS} identity providers")
                cur.execute(
                    f"INSERT INTO {TABLE} (tenant_id, provider_id, issuer, record, created_by) "
                    f"VALUES (%s, %s, %s, %s::jsonb, %s) RETURNING {_COLUMNS}",
                    (provider.tenant_id, provider.provider_id, provider.issuer, provider.record_json(), actor),
                )
                created = _row(cur.fetchone())
                _limits_changed(cur, provider.tenant_id)
                return created

        return _settled(self.pool.run("identity_provider_create", _fn))

    def update(self, provider: IdentityProvider) -> Optional[IdentityProvider]:
        def _fn(cur: Any) -> Union[Optional[IdentityProvider], _Refusal]:
            with cur.connection.transaction():
                # The same lock a create takes, so two writes cannot both pass the issuer check.
                cur.execute("SELECT 1 FROM catalog.tenants WHERE tenant_id = %s FOR UPDATE", (provider.tenant_id,))
                cur.execute(f"SELECT 1 FROM {TABLE} WHERE tenant_id = %s AND issuer = %s AND provider_id <> %s",
                            (provider.tenant_id, provider.issuer, provider.provider_id))
                if cur.fetchone():
                    return IdentityProviderConflict("this organization already has a provider for that issuer")
                cur.execute(
                    f"UPDATE {TABLE} SET issuer = %s, record = %s::jsonb, updated_at = now() "
                    f"WHERE tenant_id = %s AND provider_id = %s RETURNING {_COLUMNS}",
                    (provider.issuer, provider.record_json(), provider.tenant_id, provider.provider_id),
                )
                found = cur.fetchone()
                if found:
                    _limits_changed(cur, provider.tenant_id)
                return _row(found) if found else None

        return _settled(self.pool.run("identity_provider_update", _fn))

    def set_disabled(self, tenant_id: str, provider_id: str, disabled: bool) -> Optional[IdentityProvider]:
        def _fn(cur: Any) -> Optional[IdentityProvider]:
            cur.execute(
                f"UPDATE {TABLE} SET disabled_at = CASE WHEN %s THEN COALESCE(disabled_at, now()) END, "
                f"updated_at = now() WHERE tenant_id = %s AND provider_id = %s RETURNING {_COLUMNS}",
                (disabled, tenant_id, provider_id),
            )
            found = cur.fetchone()
            return _row(found) if found else None

        return self.pool.run("identity_provider_set_disabled", _fn)

    def delete(self, tenant_id: str, provider_id: str) -> bool:
        def _fn(cur: Any) -> bool:
            with cur.connection.transaction():
                cur.execute(f"DELETE FROM {TABLE} WHERE tenant_id = %s AND provider_id = %s",
                            (tenant_id, provider_id))
                deleted = bool(cur.rowcount > 0)
                if deleted:
                    _limits_changed(cur, tenant_id)
                return deleted

        return self.pool.run("identity_provider_delete", _fn)

    def origins(self) -> List[str]:
        def _fn(cur: Any) -> List[str]:
            cur.execute(f"SELECT DISTINCT jsonb_array_elements_text(record -> 'origins') FROM {TABLE} "
                        "WHERE disabled_at IS NULL")
            return [str(origin) for (origin,) in cur.fetchall()]

        return self.pool.run("identity_provider_origins", _fn)


record_slot: RecordSlot[IdentityProviderRecord] = RecordSlot(PostgresIdentityProviderRecord)
get_identity_provider_record = record_slot.get
set_identity_provider_record = record_slot.set

_cache_lock = WorkerLock()
_providers_cache: Dict[str, Tuple[float, Tuple[IdentityProvider, ...]]] = {}
_origins_cache: Optional[Tuple[float, FrozenSet[str]]] = None


def tenant_providers(tenant_id: str) -> Tuple[IdentityProvider, ...]:
    """The organization's providers, disabled ones included, read at most every ``RECORD_CACHE_SECONDS``.

    Raises whatever the record raises: a caller that authenticates with it
    answers 503, never "no such provider".
    """
    tenant = normalize_tenant_id(tenant_id)
    now = time.monotonic()
    hit = _providers_cache.get(tenant)
    if hit is not None and now - hit[0] < RECORD_CACHE_SECONDS:
        return hit[1]
    providers = tuple(get_identity_provider_record().providers(tenant))
    with _cache_lock:
        _providers_cache[tenant] = (now, providers)
    return providers


def tenant_provider(tenant_id: str, provider_id: str) -> Optional[IdentityProvider]:
    """One of the organization's providers by id, through the same cache."""
    return next((p for p in tenant_providers(tenant_id) if p.provider_id == provider_id), None)


def provider_for_issuer(tenant_id: str, issuer: str) -> Optional[IdentityProvider]:
    """The organization's provider whose issuer is exactly ``issuer``, enabled or not."""
    return next((p for p in tenant_providers(tenant_id) if p.issuer == issuer), None)


def cached_origins() -> Optional[FrozenSet[str]]:
    """``allowed_origins`` when this process read it within ``ORIGIN_CACHE_SECONDS``, else None (no read made)."""
    hit = _origins_cache
    return hit[1] if hit is not None and time.monotonic() - hit[0] < ORIGIN_CACHE_SECONDS else None


def allowed_origins() -> FrozenSet[str]:
    """Every origin an enabled provider on the stack lists, read at most every ``ORIGIN_CACHE_SECONDS``.

    A read that fails keeps the last answer (empty before the first), so
    a catalog outage never widens what a preflight allows.
    """
    global _origins_cache
    now = time.monotonic()
    hit = _origins_cache
    if hit is not None and now - hit[0] < ORIGIN_CACHE_SECONDS:
        return hit[1]
    try:
        origins = frozenset(get_identity_provider_record().origins())
    except Exception as exc:
        logger.error("identity_provider_origins_read_failed", error=str(exc), error_type=type(exc).__name__,
                     exc_info=True)
        origins = hit[1] if hit is not None else frozenset()
    with _cache_lock:
        _origins_cache = (now, origins)
    return origins


def forget_providers(tenant_id: Optional[str] = None) -> None:
    """Drop the cached reads (the process that changed a provider, tests)."""
    global _origins_cache
    with _cache_lock:
        if tenant_id is None:
            _providers_cache.clear()
        else:
            _providers_cache.pop(normalize_tenant_id(tenant_id), None)
        _origins_cache = None


def with_stamps(provider: IdentityProvider, stored: IdentityProvider) -> IdentityProvider:
    """``provider`` (new field values) carrying ``stored``'s columns: who made it, when, and whether it is disabled."""
    return replace(provider, disabled_at=stored.disabled_at, created_by=stored.created_by,
                   created_at=stored.created_at, updated_at=stored.updated_at)


__all__ = [
    "AUDIENCE_CLAIMS", "DEFAULT_NAME_CLAIM", "DEFAULT_TOKEN_SECONDS", "IdentityProvider",
    "IdentityProviderConflict", "IdentityProviderInvalid", "IdentityProviderRecord", "MAX_AUDIENCES",
    "MAX_ORIGINS", "MAX_PROVIDERS", "MAX_PUBLIC_KEYS", "MAX_SURFACES", "MAX_TOKEN_SECONDS",
    "MIN_TOKEN_SECONDS", "NO_NAME_CLAIM", "ORIGIN_CACHE_SECONDS", "PROVIDER_ID_PATTERN",
    "PostgresIdentityProviderRecord",
    "RECORD_CACHE_SECONDS", "TABLE", "allowed_origins", "cached_origins", "forget_providers", "get_identity_provider_record",
    "origin_refusal", "provider_for_issuer", "provider_from_fields", "public_key_refusal",
    "set_identity_provider_record", "tenant_provider", "tenant_providers", "with_stamps",
]
