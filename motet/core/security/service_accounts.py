"""
Motet - Service Account Token Management

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Service account token management for CLI and automation use cases.
    Provides secure token generation, verification, and revocation for
    tokens used in CI/CD pipelines and automated workflows.

    Every account has one scope. ``deploy`` (the default) reaches only the
    deploy routes (``/api/v1/deploy`` and below) and ``/api/v1/identity/me``:
    what ``motet deploy`` needs. ``api`` reaches every route a member with
    its roles may call. ``cost`` reaches only the cost reads (``GET`` under
    ``/api/v1/cost``) and ``erase`` only the route that deletes all of a
    person's data (``POST /api/v1/privacy/people/{id}/delete-all``), each
    with ``/api/v1/identity/me``: what an application's backend needs to
    read what its users cost, or to erase one of them, and nothing else. A
    scope narrows what the account's roles allow; it grants nothing, so an
    ``erase`` account still needs ``tenant-admin``. A token lives 90 days
    unless its creator asks for longer, 365 at most.

    Tokens also carry OpenAI-compatible facade policy: an optional
    execution mode binding, a model allowlist, and optional force_thinking for
    clients that never send reasoning opt-in. Clients such as Cursor can only
    supply a base URL, an API key, and a model string, so facade authorization is
    bound to the token rather than to request headers.

    A token (``sa_*``) is shown once, at creation. Everything stored,
    listed and logged uses its **reference** (``sah_`` + 32 hex characters
    of the token's SHA-256), which cannot authenticate: the record's row,
    Valkey key names, the metadata ``id``, API listings and logs never
    hold the token itself. Only ``verify_service_account`` accepts a token;
    ``get_service_account`` and ``revoke_service_account`` also accept a
    reference.

Dependencies:
    - motet.core.security.service_account_record: the record (Postgres)
    - motet.core.records.cache: the read-through copy in Valkey
    - redis: Redis client for the copy
    - hashlib / secrets: token references and random tokens
    - pydantic: token metadata model
    - motet.core.distributed.tenant_keys: the platform key helper

Usage:
    from motet.core.security.service_accounts import ServiceAccountManager, token_ref
    from motet.core.distributed.redis_manager import get_sync_redis_client

    sa_manager = ServiceAccountManager(get_sync_redis_client("service_accounts"))
    token = sa_manager.create_service_account(
        name="ci-pipeline", tenant_id="acme-corp", project_id="production",
        roles=[], created_by="alice@acme.com", scope="deploy",   # 90 days by default
    )
    scope_allows(meta.scope, "/api/v1/deploy/upload", "POST")  # True; "/api/v1/chat" is False
    meta = sa_manager.verify_service_account(token)   # authenticates
    meta.id == token_ref(token)                        # the reference
    sa_manager.revoke_service_account(meta.id)         # revoke by reference

Notes:
    - The record is ``catalog.service_accounts`` (the API holds its login).
      Valkey holds a read-through copy, all platform keys (an account is
      looked up by its reference before its tenant is known):
      ``motet:auth:service_account_row:{ref}`` (hash) and the locator
      ``motet:auth:service_account:{ref}`` -> tenant, filled together from
      the record on a miss (or the locator ``-`` for an account that is
      missing, revoked or expired), with a backstop TTL. Create and revoke
      write the record, then drop the copy. A create whose copy cannot be
      dropped (Valkey takes no write) revokes its own row and raises, and
      ``discard_created`` does the same for a caller that could not read the
      new account back: the record holds no live row for a token nobody
      was handed.
    - Revocation is ``revoked_at`` in the record, so a lost Valkey cannot
      bring a revoked account back.
    - ``scope`` is required on every stored account: a row without one does
      not parse and its token is refused. ``scope_allows`` is checked where a
      request authenticates (``motet.core.security.auth``), 403 otherwise.
    - ``last_used_at`` is Valkey only: ``motet:auth:service_account_used:{ref}``,
      written on every verify.
    - facade_mode / allowed_models / force_thinking / agent_id are consumed by
      motet.interfaces.api.openai_compat; absent values fall back to
      Config defaults (allowlist deny-all; force_thinking off; agent_id empty)
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple
from pydantic import BaseModel, Field, field_serializer

from motet.core.distributed.tenant_keys import product_key
from motet.core.records import cache as records_cache
from motet.core.security.service_account_record import (
    ServiceAccountRecord,
    ServiceAccountRow,
    get_service_account_record,
)

import structlog
from motet.core.utils.env import parse_flag
from motet.core.utils.redis_decode import decode_bytes, redis_text

logger = structlog.get_logger(__name__)

# The locator's value for a cached "no such account" (missing, revoked or expired).
_ABSENT = "-"


def locator_key(ref: str) -> str:
    """``motet:auth:service_account:{ref}``: the account's tenant (or ``-`` for none)."""
    return product_key(f"auth:service_account:{ref}")


def generation_key(ref: str) -> str:
    """``motet:auth:service_account_gen:{ref}``: the generation guarding the account's copy."""
    return product_key(f"auth:service_account_gen:{ref}")


def data_key(ref: str) -> str:
    """``motet:auth:service_account_row:{ref}``: the account's fields."""
    return product_key(f"auth:service_account_row:{ref}")


def used_key(ref: str) -> str:
    """``motet:auth:service_account_used:{ref}``: when the token last verified."""
    return product_key(f"auth:service_account_used:{ref}")


Scope = Literal["deploy", "api", "cost", "erase"]
SCOPE_DEPLOY: Scope = "deploy"
SCOPE_API: Scope = "api"
SCOPE_COST: Scope = "cost"
SCOPE_ERASE: Scope = "erase"
SCOPES = (SCOPE_DEPLOY, SCOPE_API, SCOPE_COST, SCOPE_ERASE)
DEFAULT_EXPIRES_DAYS = 90
MAX_EXPIRES_DAYS = 365
# What a ``deploy`` token reaches: the deploy routes, and who it is.
_DEPLOY_PREFIX = "/api/v1/deploy"
_DEPLOY_EXACT = frozenset({"/api/v1/identity/me"})
# What a ``cost`` token reaches: the cost reads. What an ``erase`` token reaches: deleting all of a person's data.
_COST_PREFIX = "/api/v1/cost"
_ERASE_PATH = re.compile(r"/api/v1/privacy/people/[^/]+/delete-all")
_IDENTITY_ME = "/api/v1/identity/me"
# What each narrow scope reaches, for the refusal a caller reads.
SCOPE_REACH: Dict[str, str] = {
    SCOPE_DEPLOY: "the deploy routes",
    SCOPE_COST: "the cost reads (GET /api/v1/cost/...)",
    SCOPE_ERASE: "deleting all of a person's data (POST /api/v1/privacy/people/{id}/delete-all)",
}


def scope_allows(scope: str, path: str, method: str = "GET") -> bool:
    """True when a token of ``scope`` may send ``method`` to ``path``."""
    if scope == SCOPE_API:
        return True
    clean = path.rstrip("/") or "/"
    verb = (method or "GET").upper()
    if scope == SCOPE_DEPLOY:
        return clean == _DEPLOY_PREFIX or clean.startswith(_DEPLOY_PREFIX + "/") or clean in _DEPLOY_EXACT
    if clean == _IDENTITY_ME and verb in ("GET", "HEAD"):
        return scope in (SCOPE_COST, SCOPE_ERASE)
    if scope == SCOPE_COST:
        return verb in ("GET", "HEAD") and clean.startswith(_COST_PREFIX + "/")
    if scope == SCOPE_ERASE:
        return verb == "POST" and _ERASE_PATH.fullmatch(clean) is not None
    return False


class ServiceAccountToken(BaseModel):
    """Service account token metadata."""
    
    id: str = Field(..., description="Token reference (format: sah_*); identifies the token and cannot authenticate")
    name: str = Field(..., description="Human-readable service account name")
    principal_id: str = Field(..., description="Principal ID for this service account")
    tenant_id: str = Field(..., description="Tenant ID for multi-tenant isolation")
    project_id: Optional[str] = Field(None, description="The project inside the organization the account works in")
    roles: List[str] = Field(default_factory=list, description="Roles assigned to this service account")
    scope: Scope = Field(
        ...,
        description=(
            "What the token reaches: deploy (the deploy routes and identity/me only), api (every route its roles "
            "allow), cost (the cost reads only) or erase (deleting all of a person's data only)"
        ),
    )
    created_at: datetime = Field(..., description="Token creation timestamp")
    expires_at: datetime = Field(..., description="Token expiration timestamp")
    created_by: str = Field(..., description="Principal who created this token")
    last_used_at: Optional[datetime] = Field(None, description="Last time token was used")
    facade_mode: Optional[str] = Field(
        None,
        description=(
            "OpenAI-compatible facade execution mode for this token: passthrough, "
            "hosted_tools, or agent. None falls back to the configured default."        ),
    )
    allowed_models: List[str] = Field(
        default_factory=list,
        description=(
            "Facade model allowlist as 'provider/model' ids. Empty falls back "
            "to the configured default allowlist, which is deny-all unless explicitly set."
        ),
    )
    force_thinking: Optional[bool] = Field(
        None,
        description=(
            "When true, the OpenAI facade enables thinking for CAP_REASONING models even "
            "without client opt-in. None falls back to MOTET_OPENAI_COMPAT_FORCE_THINKING."
        ),
    )
    force_thinking_effort: Optional[str] = Field(
        None,
        description=(
            "Default reasoning effort when force_thinking applies and the client omits "
            "effort. None falls back to MOTET_OPENAI_COMPAT_FORCE_THINKING_EFFORT."
        ),
    )
    agent_id: Optional[str] = Field(
        None,
        description=(
            "Default Motet agent id for OpenAI facade agent mode when the client omits "
            "motet_agent_id. None falls back to MOTET_OPENAI_COMPAT_DEFAULT_AGENT_ID."
        ),
    )
    
    @field_serializer("created_at", "expires_at", "last_used_at")
    def serialize_datetime(self, value: Optional[datetime], _info) -> Optional[str]:
        """Serialize datetime fields to ISO format strings."""
        if value is None:
            return None
        return value.isoformat()


TOKEN_PREFIX = "sa_"
REF_PREFIX = "sah_"


def token_ref(token: str) -> str:
    """The non-secret reference for a token: what is stored, listed, logged and revoked by."""
    return REF_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]


def _parse_token_data(token_data: Dict[Any, Any]) -> ServiceAccountToken:
    parsed: Dict[str, Any] = {}
    for raw_key, raw_value in token_data.items():
        k = redis_text(raw_key)
        v = decode_bytes(raw_value)
        if k in ("created_at", "expires_at", "last_used_at"):
            parsed[k] = datetime.fromisoformat(v) if v and v != "None" else None
        elif k in ("roles", "allowed_models"):
            parsed[k] = json.loads(v) if v else []
        elif k == "force_thinking":
            parsed[k] = parse_flag(v, None)
        elif k in ("project_id", "facade_mode", "force_thinking_effort", "agent_id"):
            parsed[k] = v if v and v != "None" else None
        else:
            parsed[k] = v
    return ServiceAccountToken(**parsed)


class ServiceAccountManager:
    """Manage service account tokens for CLI/automation.

    Postgres (``catalog.service_accounts``, ``service_account_record``) is
    the record; Valkey holds a read-through copy for verification.
    """

    def __init__(self, redis_client, record: Optional[ServiceAccountRecord] = None):
        """
        Initialize service account manager.

        Args:
            redis_client: Synchronous Redis client instance (the read-through copy)
            record: The service account record (the process's Postgres record when omitted)
        """
        self.redis = redis_client
        self._record = record

    @property
    def record(self) -> ServiceAccountRecord:
        return self._record if self._record is not None else get_service_account_record()

    @staticmethod
    def _ref_of(token_or_ref: str) -> Optional[str]:
        if token_or_ref.startswith(TOKEN_PREFIX):
            return token_ref(token_or_ref)
        if token_or_ref.startswith(REF_PREFIX):
            return token_or_ref
        return None

    # --- the read-through copy ---

    def _cached_fields(self, ref: str) -> Tuple[Optional[str], Optional[Dict[Any, Any]], Any]:
        """(tenant, hash fields, generation) from Valkey; tenant ``ABSENT`` for a cached "no such account"."""
        pipe = self.redis.pipeline()
        pipe.get(locator_key(ref))
        pipe.get(generation_key(ref))
        pipe.hgetall(data_key(ref))
        located, generation, fields = pipe.execute()
        tenant = (decode_bytes(located) or "").strip() if located is not None else ""
        if not tenant:
            return None, None, generation
        if tenant == _ABSENT:
            return _ABSENT, None, generation
        return tenant, fields or None, generation

    def _fill(self, ref: str, row: Optional[ServiceAccountRow], generation: Any) -> None:
        """Copy the record's row into Valkey; a missing, revoked or expired one as the absent marker."""
        if row is None or not row.live():
            records_cache.fill(self.redis, generation_key(ref), generation,
                               [records_cache.CacheTarget(locator_key(ref), _ABSENT)], label="service_account")
            return
        remaining = int((_utc(row.expires_at) - datetime.now(timezone.utc)).total_seconds())
        records_cache.fill(
            self.redis, generation_key(ref), generation,
            [records_cache.CacheTarget(data_key(ref), dict(row.fields)),
             records_cache.CacheTarget(locator_key(ref), row.tenant_id)],
            ttl=remaining, label="service_account",
        )

    def _invalidate(self, ref: str) -> bool:
        keys = [data_key(ref), locator_key(ref), used_key(ref)]
        return records_cache.invalidate_retrying(self.redis, generation_key(ref), keys,
                                                 label="service_account", what=ref)

    def _active(self, ref: str, tenant_id: Optional[str] = None) -> Optional[ServiceAccountToken]:
        """Active metadata for a reference: Valkey first, the record on a miss; None when missing,
        revoked, expired, unreadable, or in another tenant than ``tenant_id``."""
        tenant, fields, generation = self._cached_fields(ref)
        if tenant == _ABSENT:
            return None
        if not fields:
            row = self.record.get(ref)
            self._fill(ref, row, generation)
            if row is None or not row.live():
                if row is not None and row.revoked_at is not None:
                    logger.warning("Service account token revoked", token_ref=ref)
                return None
            tenant, fields = row.tenant_id, row.fields
        if tenant_id and tenant != tenant_id:
            return None
        try:
            meta = _parse_token_data(fields)
        except Exception as e:
            logger.error("Failed to parse service account token", token_ref=ref, error=str(e), exc_info=True)
            return None
        if datetime.utcnow() > meta.expires_at:
            logger.warning("Service account token expired", token_ref=ref, expires_at=meta.expires_at.isoformat())
            return None
        used = decode_bytes(self.redis.get(used_key(ref)))
        if used:
            meta.last_used_at = datetime.fromisoformat(used)
        return meta

    # --- public API ---

    def create_service_account(
        self,
        name: str,
        tenant_id: str,
        project_id: Optional[str],
        roles: List[str],
        created_by: str,
        scope: Scope = SCOPE_DEPLOY,
        expires_days: int = DEFAULT_EXPIRES_DAYS,
        facade_mode: Optional[str] = None,
        allowed_models: Optional[List[str]] = None,
        force_thinking: Optional[bool] = None,
        force_thinking_effort: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> str:
        """
        Create a new service account token.

        Args:
            name: Human-readable service account name (e.g., "ci-pipeline")
            tenant_id: Tenant ID for multi-tenant isolation
            project_id: The project inside the organization the account works in (e.g., "default")
            roles: List of roles assigned to this service account
            created_by: Principal ID who created this token
            scope: ``deploy`` (the default; the deploy routes only) or ``api`` (every route)
            expires_days: Token lifetime in days, 1 to 365 (default: 90)
            facade_mode: Optional OpenAI facade mode binding
            allowed_models: Optional facade model allowlist as "provider/model" ids
            force_thinking: Optional facade force-thinking policy
            force_thinking_effort: Optional default effort when force_thinking applies
            agent_id: Optional default Motet agent id for facade agent mode

        Returns:
            The token (format: sa_*), shown only here; ``token_ref(token)`` names it afterwards.

        Raises:
            ValueError: If name, tenant_id or project_id is empty, the scope is
                unknown, or the lifetime is outside 1 to 365 days
        """
        if scope not in SCOPES:
            raise ValueError(f"Service account scope must be one of {', '.join(SCOPES)}")
        if not 1 <= int(expires_days) <= MAX_EXPIRES_DAYS:
            raise ValueError(f"Service account lifetime must be 1 to {MAX_EXPIRES_DAYS} days")
        if not name or not name.strip():
            raise ValueError("Service account name cannot be empty")
        if not tenant_id or not tenant_id.strip():
            raise ValueError("Tenant ID cannot be empty")
        if not project_id or not str(project_id).strip():
            raise ValueError("Project ID cannot be empty")

        tenant_id = tenant_id.strip()
        project_id = str(project_id).strip()

        random_part = secrets.token_urlsafe(32)
        timestamp = datetime.utcnow().strftime("%Y%m%d")
        token = f"{TOKEN_PREFIX}{timestamp}_{random_part}_{name.replace(' ', '-').lower()}"
        ref = token_ref(token)

        now = datetime.utcnow()
        token_meta = ServiceAccountToken(
            id=ref,
            name=name,
            principal_id=f"service-account:{name}",
            tenant_id=tenant_id,
            project_id=project_id,
            roles=roles,
            scope=scope,
            created_at=now,
            expires_at=now + timedelta(days=expires_days),
            created_by=created_by,
            last_used_at=None,
            facade_mode=facade_mode,
            allowed_models=list(allowed_models or []),
            force_thinking=force_thinking,
            force_thinking_effort=force_thinking_effort,
            agent_id=agent_id,
        )
        token_data = token_meta.model_dump(mode="json")
        token_data["created_at"] = token_meta.created_at.isoformat()
        token_data["expires_at"] = token_meta.expires_at.isoformat()
        token_data.pop("last_used_at", None)
        fields = {k: json.dumps(v) if isinstance(v, (list, dict)) else str(v) for k, v in token_data.items()}

        self.record.insert(ServiceAccountRow(
            ref=ref, tenant_id=tenant_id, project_id=project_id, name=name, fields=fields,
            created_at=_utc(token_meta.created_at), expires_at=_utc(token_meta.expires_at),
        ))
        # A cached "no such account" for this reference (never expected) must not outlive the create.
        if not self._invalidate(ref):
            # Valkey takes no write, so the token could not be verified: nobody is handed it, and
            # a live row for a token nobody holds must not stay in the record.
            self.discard_created(token)
            raise RuntimeError("the service account could not be created: its token store takes no write; "
                               "nothing was kept, try again")

        logger.info(
            "Service account created",
            token_ref=ref,
            name=name,
            tenant_id=tenant_id,
            project_id=project_id,
            scope=scope,
            expires_at=token_meta.expires_at.isoformat(),
            created_by=created_by,
        )
        return token

    def discard_created(self, token: str) -> bool:
        """Revoke, in the record, an account whose create did not finish, so no live row is left
        for a token nobody was handed. Reads nothing from Valkey; drops the copy when it can.

        Returns:
            True if the record's row is now revoked
        """
        ref = token_ref(token)
        try:
            revoked = bool(self.record.revoke(ref, datetime.now(timezone.utc)))
        except Exception as e:
            logger.error("Service account left in the record after a failed create", token_ref=ref,
                         error=str(e), error_type=type(e).__name__, exc_info=True)
            return False
        self._invalidate(ref)
        logger.warning("Service account create did not finish; its record row is revoked",
                       token_ref=ref, revoked=revoked)
        return revoked

    def verify_service_account(
        self, token: str, tenant_id: Optional[str] = None
    ) -> Optional[ServiceAccountToken]:
        """
        Authenticate a token (``sa_*`` only; a reference never authenticates).

        Returns:
            ServiceAccountToken metadata (``id`` is the reference) if valid, None otherwise
        """
        if not token or not token.startswith(TOKEN_PREFIX):
            return None
        ref = token_ref(token)
        meta = self._active(ref, tenant_id)
        if meta is None:
            logger.warning("Service account token not accepted", token_ref=ref)
            return None
        now = datetime.utcnow()
        remaining = int((meta.expires_at - now).total_seconds())
        self.redis.set(used_key(ref), now.isoformat(), ex=max(remaining, 1))
        meta.last_used_at = now
        logger.debug("Service account token verified", token_ref=ref, name=meta.name)
        return meta

    def get_service_account(
        self, token_or_ref: str, tenant_id: Optional[str] = None
    ) -> Optional[ServiceAccountToken]:
        """Active metadata by token or reference, for management; does not count as a use."""
        ref = self._ref_of(token_or_ref or "")
        return self._active(ref, tenant_id) if ref else None

    def revoke_service_account(self, token_or_ref: str) -> bool:
        """
        Revoke a service account by token or reference.

        The revocation is the record's (``revoked_at``), so it survives the
        loss of Valkey; the copy is dropped in the same step.

        Returns:
            True if revoked, False if not found (or already revoked or expired), or if
            the copy could not be dropped (the revocation is recorded; retry)
        """
        ref = self._ref_of(token_or_ref or "")
        if not ref:
            return False
        meta = self._active(ref)
        if meta is None:
            return False
        if not self.record.revoke(ref, datetime.now(timezone.utc)):
            return False
        if not self._invalidate(ref):
            return False
        logger.info("Service account token revoked", token_ref=ref, name=meta.name)
        return True

    def list_service_accounts(
        self,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None
    ) -> List[ServiceAccountToken]:
        """
        List active service accounts (optionally filtered by tenant and project), from the record.

        Each entry's ``id`` is the token's reference, never the token.
        """
        accounts = []
        for row in self.record.list_active(tenant_id, project_id):
            try:
                meta = _parse_token_data(row.fields)
            except Exception as e:
                logger.error("Failed to parse service account token", token_ref=row.ref, error=str(e))
                continue
            used = decode_bytes(self.redis.get(used_key(row.ref)))
            if used:
                meta.last_used_at = datetime.fromisoformat(used)
            accounts.append(meta)
        return accounts


def _utc(moment: datetime) -> datetime:
    """A naive UTC datetime (how the model holds them) as an aware one."""
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


__all__ = [
    "DEFAULT_EXPIRES_DAYS",
    "MAX_EXPIRES_DAYS",
    "REF_PREFIX",
    "SCOPES",
    "SCOPE_API",
    "SCOPE_COST",
    "SCOPE_DEPLOY",
    "SCOPE_ERASE",
    "SCOPE_REACH",
    "ServiceAccountManager",
    "ServiceAccountToken",
    "TOKEN_PREFIX",
    "scope_allows",
    "token_ref",
]

