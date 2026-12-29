"""
Motet - Provider Key Resolver

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The one place runtime code finds the key for a model provider call.
    ``resolve_provider_key`` looks principal, then tenant, then platform,
    and returns the key with its ``key_source`` (``principal``, ``tenant``
    or ``platform``), or raises ``ProviderKeyRefused`` saying why there is
    none. Model inference, streaming and image generation, video
    transcription and the models list's readiness all ask it.

    - **Principal.** In the lookup, unused: no surface stores a per-user
      key, so the step finds nothing.
    - **Tenant.** The tenant's own key is the vault row
      ``provider:{provider}`` in the tenant's home, a typed document
      (``ProviderKeyDocument``: ``kind: api_key``, the key, optional
      ``base_url``, ``organization``, ``project`` and per-model prices).
      A tenant key, when present, is always the one used: if the provider
      rejects it the call fails (``ProviderKeyRejected``) and nothing
      retries on the platform's key. A row that cannot be read fails the
      call too, so a vault outage never moves a tenant's spend onto the
      platform.
    - **Platform.** Only when the tenant has no key and the tenant's
      provider policy allows the platform's key for that provider (and,
      for a call, its allowance is not used up under ``refuse``): the
      platform row ``{provider}_api_key`` (home ``motet``), then this
      process's configuration.

    A tenant key's ``base_url`` is validated when stored and again before
    each call (``validate_base_url``: https, no credentials in the URL,
    every resolved address public). A call with one runs only in a process
    that reads the vault as that one tenant (a seat's lease,
    ``tenant_bound_process``); anywhere else the
    resolver refuses it.

Dependencies:
    - motet_sdk.vault_ids: ``provider:`` ids
    - motet.core.security.endpoint_urls: ``endpoint_url_refusal``, the check
      every tenant-chosen endpoint passes (every resolved address public)
    - motet.core.security.vault_client: the process's vault client
      (``read_as_runtime``: in-process, or ``/resolve`` with a seat lease)
    - motet.core.config: the platform's own keys in this process
    - pydantic: the key document and per-model prices

Usage:
    from motet.core.models.provider_keys import (
        ProviderKeyRefused, resolve_provider_key, raise_if_key_rejected,
    )

    key = resolve_provider_key(tenant_id="acme", principal_id="u1", provider="openai")
    adapter = adapter_registry.build("openai", "responses", credentials=key.adapter_credentials())
    try:
        response = adapter.complete(request)
    except Exception as exc:
        raise_if_key_rejected(exc, key)  # ProviderKeyRejected on a tenant key's 401/403
        raise

Notes:
    - Reads go through the process's vault client, which keeps a read for
      five minutes and drops it on ``vault.credential_changed``; the
      resolver keeps no copy of its own and never logs a key. A process
      whose vault client cannot be built reads as a failed read, never as
      "no key": a tenant's call is refused rather than moved to the
      platform's key.
    - ``purpose="status"`` (readiness, the Model keys page) skips the
      tenant-seat and DNS checks a call makes, so the API can say whose
      key a call would use.
    - ``local`` and ``mock`` need no key; callers check
      ``provider_requires_api_key`` first.
"""

from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from motet_sdk.vault_ids import is_provider_credential, provider_credential_id  # noqa: F401 - re-exported

logger = structlog.get_logger(__name__)

# Cloud providers a tenant may bring a key for.
KNOWN_PROVIDERS: Tuple[str, ...] = ("openai", "anthropic", "gemini", "xai", "moonshot", "deepseek", "meta")
# Providers whose adapters honour a ``base_url`` on the key (the Gemini SDK client takes none).
BASE_URL_PROVIDERS = frozenset(KNOWN_PROVIDERS) - {"gemini"}
PROVIDERS_WITHOUT_API_KEY = frozenset({"mock"})

# Where an admin sets a key, as a refusal says it.
_WHERE = "in Manage, under Credentials › Model keys"
# Finds a refusal for want of a key in a failure's text (it crosses workers as text): the caller is shown it.
MODEL_KEY_REFUSAL_RE = re.compile(
    r"(?:No [\w ]+ key is configured for this organization or the platform"
    r"|This organization uses its own [\w ]+ key and has none set"
    r"|This organization's allowance for the platform's model keys is used up for this period)"
    r"\. An admin can add [^.]+ " + re.escape(_WHERE) + r"\."
)

PROVIDER_KEY_KIND_API_KEY = "api_key"

# Display names for messages a tenant reads.
PROVIDER_LABELS: Dict[str, str] = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "gemini": "Gemini",
    "xai": "xAI",
    "moonshot": "Moonshot",
    "deepseek": "DeepSeek",
    "meta": "Meta",
}


class KeySource(str, Enum):
    """Whose key paid for a provider call."""

    PRINCIPAL = "principal"
    TENANT = "tenant"
    PLATFORM = "platform"


class ModelPrice(BaseModel):
    """A tenant's price for one model, in USD per million tokens."""

    model_config = ConfigDict(extra="forbid")

    input_per_mtok: float = Field(..., ge=0, description="USD per million prompt tokens", json_schema_extra={"example": 0.2})
    output_per_mtok: float = Field(..., ge=0, description="USD per million output tokens", json_schema_extra={"example": 0.6})
    cache_read_per_mtok: Optional[float] = Field(
        default=None, ge=0, description="USD per million cached prompt tokens read; the input price when unset",
        json_schema_extra={"example": 0.05},
    )


class ProviderKeyDocument(BaseModel):
    """A tenant's key for one provider, stored as the vault row ``provider:{provider}``."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["api_key"] = Field(default="api_key", description="Credential kind", json_schema_extra={"example": "api_key"})
    api_key: str = Field(..., min_length=1, description="The provider API key", json_schema_extra={"example": "sk-..."})
    base_url: Optional[str] = Field(
        default=None, description="An OpenAI-compatible endpoint to call instead of the provider's own (https, public)",
        json_schema_extra={"example": "https://gateway.example.com/v1"},
    )
    organization: Optional[str] = Field(default=None, description="Provider organization id", json_schema_extra={"example": "org-123"})
    project: Optional[str] = Field(default=None, description="Provider project id", json_schema_extra={"example": "proj_123"})
    models: Dict[str, ModelPrice] = Field(
        default_factory=dict, description="Prices for models the catalog does not price as this tenant pays, by model id",
        json_schema_extra={"example": {"my-llama": {"input_per_mtok": 0.2, "output_per_mtok": 0.6}}},
    )
    set_at: Optional[str] = Field(default=None, description="When the key was set (ISO 8601)", json_schema_extra={"example": "2026-10-08T12:00:00Z"})
    set_by: Optional[str] = Field(default=None, description="Principal that set the key", json_schema_extra={"example": "admin@acme"})
    tested_at: Optional[str] = Field(default=None, description="When the key last passed a validation call", json_schema_extra={"example": "2026-10-08T12:00:00Z"})
    unpriced_models: List[str] = Field(
        default_factory=list,
        description="Models the key's own endpoint listed at its last check that have neither a catalog nor a tenant price",
        json_schema_extra={"example": ["my-llama-70b"]},
    )

    @field_validator("api_key")
    @classmethod
    def _strip_key(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError("api_key is empty")
        return value

    @field_validator("base_url", "organization", "project")
    @classmethod
    def _blank_is_none(cls, value: Optional[str]) -> Optional[str]:
        value = (value or "").strip()
        return value or None

    @property
    def last_four(self) -> str:
        return self.api_key[-4:]

    def __repr__(self) -> str:  # never print the key
        return f"ProviderKeyDocument(kind={self.kind!r}, last_four={self.last_four!r}, base_url={self.base_url!r})"

    __str__ = __repr__


class ProviderKeyError(Exception):
    """A provider call cannot use a key; ``reason`` is a stable code, the message is for the tenant."""

    def __init__(self, provider: str, reason: str, message: str) -> None:
        super().__init__(message)
        self.provider = provider
        self.reason = reason


class ProviderKeyRefused(ProviderKeyError):
    """No key a call may use: ``no_key``, ``platform_not_allowed``, ``allowance_exhausted``,
    ``endpoint_refused``, ``endpoint_needs_seat``, ``invalid_key_document`` or ``unreadable``."""


class ProviderKeyRejected(ProviderKeyError):
    """The provider answered 401 or 403 to the tenant's (or principal's) own key; never retried on the platform key."""

    def __init__(self, provider: str, status_code: int, key_source: KeySource) -> None:
        label = PROVIDER_LABELS.get(provider, provider)
        whose = "your" if key_source == KeySource.PRINCIPAL else "your organization's"
        super().__init__(
            provider,
            "key_rejected",
            f"{label} rejected {whose} {label} API key (HTTP {status_code}). "
            f"Replace it {_WHERE}; the call was not retried on another key.",
        )
        self.status_code = status_code
        self.key_source = key_source


@dataclass(frozen=True)
class ResolvedProviderKey:
    """The key a provider call uses and whose it is."""

    provider: str
    key_source: KeySource
    api_key: str = field(repr=False)
    base_url: Optional[str] = None
    organization: Optional[str] = None
    project: Optional[str] = None
    models: Dict[str, ModelPrice] = field(default_factory=dict)
    # Headers sent with every request; a model endpoint's sign-in can be one.
    headers: Dict[str, str] = field(default_factory=dict, repr=False)
    # None for a provider's own address. For an address someone configured: the private ranges it may
    # resolve into (none for an organization's), and its connections are checked (``endpoint_client``).
    endpoint_ranges: Optional[Tuple[str, ...]] = None

    @property
    def last_four(self) -> str:
        return self.api_key[-4:]

    def adapter_credentials(self) -> Dict[str, Any]:
        """Credentials as adapters read them (``api_key`` and ``{provider}_api_key``; ``base_url`` etc. when set)."""
        out: Dict[str, Any] = {"api_key": self.api_key, f"{self.provider}_api_key": self.api_key}
        if self.base_url:
            out["base_url"] = self.base_url
        if self.organization:
            out["organization"] = self.organization
        if self.project:
            out["project"] = self.project
        if self.headers:
            out["default_headers"] = dict(self.headers)
        if self.endpoint_ranges is not None:
            out["endpoint_ranges"] = list(self.endpoint_ranges)
        return out

    def price_for(self, model_name: Optional[str]) -> Optional[ModelPrice]:
        """The tenant's own price for ``model_name``, when its key sets one."""
        if not model_name or not self.models:
            return None
        return self.models.get(str(model_name))


# ---------------------------------------------------------------------------
# base_url
# ---------------------------------------------------------------------------


def validate_base_url(
    url: str,
    *,
    resolve: bool = True,
    resolver: Callable[..., Any] = socket.getaddrinfo,
) -> Optional[str]:
    """Why a tenant ``base_url`` is refused, or None: https, no credentials, every resolved address public."""
    from motet.core.security.endpoint_urls import endpoint_url_refusal

    return endpoint_url_refusal(url, resolve=resolve, resolver=resolver)


def tenant_bound_process() -> bool:
    """True when this process reads the vault as one tenant: a seat with its lease."""
    return bool(os.environ.get("MOTET_VAULT_RESOLVE_URL", "").strip() and os.environ.get("MOTET_VAULT_AUTH_TOKEN", "").strip())


# ---------------------------------------------------------------------------
# Policy hook
# ---------------------------------------------------------------------------


def platform_fallback_allowed(tenant_id: Optional[str], provider: str) -> bool:
    """Whether ``tenant_id`` may use the platform's key for ``provider`` (its effective provider policy)."""
    from motet.core.models.provider_policy import platform_fallback_allowed as _allowed

    return _allowed(tenant_id, provider)


def platform_allowance_refused(tenant_id: Optional[str]) -> bool:
    """True when ``tenant_id``'s allowance on platform-key spend is used up and its policy refuses past it."""
    if not tenant_id:
        return False
    from motet.core.models.provider_policy import allowance_exhausted, effective_policy

    policy = effective_policy(tenant_id)
    return (policy.allowance is not None and policy.allowance.on_exhausted == "refuse"
            and allowance_exhausted(tenant_id, policy))


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------


def provider_requires_api_key(provider: str) -> bool:
    """True when ``provider`` needs a cloud API key to run inference."""
    return str(provider or "").strip().lower() not in PROVIDERS_WITHOUT_API_KEY


def _label(provider: str) -> str:
    return PROVIDER_LABELS.get(provider, provider)


def _vault_client(vault_client: Any) -> Any:
    if vault_client is not None:
        return vault_client
    try:
        from motet.core.security.vault_client import get_vault_client

        return get_vault_client()
    except Exception as exc:
        logger.warning("provider_key_vault_unavailable", error=str(exc), error_type=type(exc).__name__)
        return None


def _read(client: Any, credential_id: str, *, tenant_id: Optional[str], project_id: Optional[str]) -> Tuple[Optional[Dict[str, Any]], str]:
    """(row data or None, why the read failed or "") for a runtime read of ``credential_id``."""
    if client is None:
        # No vault client in this process is not "no key": a tenant's call is refused, never moved to the platform.
        return None, "this process has no vault client"
    reader = getattr(client, "read_as_runtime", None)
    if reader is None:
        return None, f"{type(client).__name__} cannot read provider keys"
    return reader(credential_id, tenant_id=tenant_id, project_id=project_id)


def _principal_key(*, tenant_id: Optional[str], principal_id: Optional[str], provider: str) -> Optional[ResolvedProviderKey]:
    """A principal's own key for ``provider``: none are stored yet."""
    _ = tenant_id, principal_id, provider
    return None


def _tenant_key(
    client: Any, *, tenant_id: str, project_id: Optional[str], provider: str, purpose: str,
) -> Optional[ResolvedProviderKey]:
    data, failure = _read(client, provider_credential_id(provider), tenant_id=tenant_id, project_id=project_id)
    if failure:
        logger.warning("provider_key_tenant_read_failed", provider=provider, tenant_id=tenant_id, failure=failure)
        raise ProviderKeyRefused(
            provider, "unreadable",
            f"Could not read this organization's {_label(provider)} key ({failure}); the call was not made on another key.",
        )
    if not data:
        return None
    try:
        doc = ProviderKeyDocument.model_validate(data)
    except ValidationError as exc:
        logger.warning("provider_key_document_invalid", provider=provider, tenant_id=tenant_id,
                       errors=[e.get("msg") for e in exc.errors()])
        raise ProviderKeyRefused(
            provider, "invalid_key_document",
            f"This organization's {_label(provider)} key is not a valid key document; set it again {_WHERE}.",
        ) from None
    if doc.base_url and purpose == "call":
        if not tenant_bound_process():
            raise ProviderKeyRefused(
                provider, "endpoint_needs_seat",
                f"This organization's {_label(provider)} key points at its own endpoint, which is called only "
                "from the organization's own seats; this worker serves several organizations.",
            )
        refusal = validate_base_url(doc.base_url)
        if refusal:
            logger.warning("provider_key_endpoint_refused", provider=provider, tenant_id=tenant_id, reason=refusal)
            raise ProviderKeyRefused(
                provider, "endpoint_refused",
                f"This organization's {_label(provider)} endpoint is refused: {refusal}.",
            )
    return ResolvedProviderKey(
        provider=provider,
        key_source=KeySource.TENANT,
        api_key=doc.api_key,
        base_url=doc.base_url,
        organization=doc.organization,
        project=doc.project,
        models=dict(doc.models),
        endpoint_ranges=() if doc.base_url else None,
    )


def _endpoint_key(client: Any, *, tenant_id: Optional[str], provider: str, purpose: str) -> ResolvedProviderKey:
    """The sign-in of the model endpoint named ``provider``; never a platform provider key."""
    from motet.core.models.endpoint_store import resolve_endpoint_call
    from motet.core.seat.tenant_log import register_secrets_from

    found = resolve_endpoint_call(provider, tenant_id, vault_client=client)
    endpoint = found.endpoint
    prices = {model.name: model.price for model in endpoint.models if model.price is not None}
    # An operator's priced endpoint spends the platform's money, as its own keys do.
    if found.operator and prices and purpose == "call" and platform_allowance_refused(tenant_id):
        raise ProviderKeyRefused(
            provider, "allowance_exhausted",
            "This organization's allowance for the platform's models is used up for this period.",
        )
    credentials = endpoint.adapter_credentials()
    register_secrets_from(credentials["default_headers"])
    return ResolvedProviderKey(
        provider=provider,
        key_source=found.key_source,
        api_key=credentials["api_key"],
        base_url=endpoint.base_url,
        models=prices,
        headers=credentials["default_headers"],
        endpoint_ranges=tuple(str(r) for r in found.ranges),
    )


def platform_key_value(provider: str, *, vault_client: Any = None, cfg: Any = None, project_id: Optional[str] = None) -> Optional[str]:
    """The platform's own key for ``provider`` as this process sees it: the ``motet`` row, then configuration."""
    client = _vault_client(vault_client)
    data, failure = _read(client, f"{provider}_api_key", tenant_id=None, project_id=project_id)
    if failure:
        logger.warning("provider_key_platform_read_failed", provider=provider, failure=failure)
    if data:
        value = data.get("api_key")
        if isinstance(value, str) and value.strip():
            return value.strip()
    if cfg is None:
        from motet.core.config import get_config

        cfg = get_config()
    value = getattr(cfg, f"{provider}_api_key", None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def resolve_provider_key(
    *,
    tenant_id: Optional[str],
    provider: str,
    principal_id: Optional[str] = None,
    project_id: Optional[str] = None,
    vault_client: Any = None,
    cfg: Any = None,
    purpose: Literal["call", "status"] = "call",
) -> ResolvedProviderKey:
    """The key a call for ``tenant_id`` to ``provider`` uses (principal → tenant → platform), or ``ProviderKeyRefused``.

    A provider that is not a built-in one is a model endpoint: its own sign-in, or a refusal.
    """
    provider = str(provider or "").strip().lower()
    if not provider_requires_api_key(provider):
        raise ValueError(f"provider {provider!r} needs no API key")
    client = _vault_client(vault_client)
    if provider not in KNOWN_PROVIDERS:
        return _endpoint_key(client, tenant_id=tenant_id, provider=provider, purpose=purpose)

    found = _principal_key(tenant_id=tenant_id, principal_id=principal_id, provider=provider)
    if found is None and tenant_id:
        found = _tenant_key(client, tenant_id=tenant_id, project_id=project_id, provider=provider, purpose=purpose)
    if found is not None:
        logger.debug("provider_key_resolved", provider=provider, key_source=found.key_source.value, tenant_id=tenant_id)
        return found

    if not platform_fallback_allowed(tenant_id, provider):
        raise ProviderKeyRefused(
            provider, "platform_not_allowed",
            f"This organization uses its own {_label(provider)} key and has none set. "
            f"An admin can add one {_WHERE}.",
        )
    if purpose == "call" and platform_allowance_refused(tenant_id):
        raise ProviderKeyRefused(
            provider, "allowance_exhausted",
            f"This organization's allowance for the platform's model keys is used up for this period. "
            f"An admin can add the organization's own {_label(provider)} key {_WHERE}.",
        )
    value = platform_key_value(provider, vault_client=client, cfg=cfg, project_id=project_id)
    if not value:
        raise ProviderKeyRefused(
            provider, "no_key",
            f"No {_label(provider)} key is configured for this organization or the platform. "
            f"An admin can add one {_WHERE}.",
        )
    logger.debug("provider_key_resolved", provider=provider, key_source=KeySource.PLATFORM.value, tenant_id=tenant_id)
    return ResolvedProviderKey(provider=provider, key_source=KeySource.PLATFORM, api_key=value)


def key_status(
    *, tenant_id: Optional[str], provider: str, principal_id: Optional[str] = None,
    vault_client: Any = None, cfg: Any = None,
) -> Tuple[Optional[KeySource], Optional[str]]:
    """(whose key a call would use, or None; the refusal reason when none) without making the call's checks."""
    try:
        key = resolve_provider_key(
            tenant_id=tenant_id, provider=provider, principal_id=principal_id,
            vault_client=vault_client, cfg=cfg, purpose="status",
        )
        return key.key_source, None
    except ProviderKeyRefused as exc:
        return None, exc.reason


# ---------------------------------------------------------------------------
# A provider's answer to a tenant key
# ---------------------------------------------------------------------------

_REJECT_TYPES = {"AuthenticationError": 401, "PermissionDeniedError": 403}
_STATUS_IN_TEXT = re.compile(r"(?:error code|status(?: code)?|http)[:\s]*\b(401|403)\b|\b(401|403)\b\s*(?:unauthorized|forbidden|unauthenticated|permission_denied)", re.IGNORECASE)


def rejected_status(error: Any) -> Optional[int]:
    """401 or 403 when ``error`` (an exception, or a stream error's text) is the provider refusing the key, else None."""
    seen = 0
    current = error
    while current is not None and seen < 8:
        seen += 1
        if isinstance(current, str):
            text = current
        else:
            for attr in ("status_code", "code", "status"):
                status = getattr(current, attr, None)
                if isinstance(status, int) and status in (401, 403):
                    return status
            response = getattr(current, "response", None)
            status = getattr(response, "status_code", None)
            if isinstance(status, int) and status in (401, 403):
                return status
            name = type(current).__name__
            if name in _REJECT_TYPES:
                return _REJECT_TYPES[name]
            text = str(current)
        for name, status in _REJECT_TYPES.items():
            if name in text:
                return status
        match = _STATUS_IN_TEXT.search(text)
        if match:
            return int(match.group(1) or match.group(2))
        if isinstance(current, str):
            return None
        current = current.__cause__ or current.__context__
    return None


def raise_if_key_rejected(error: BaseException, key: Optional[ResolvedProviderKey]) -> None:
    """Raise ``ProviderKeyRejected`` from ``error`` when the provider refused a tenant's or principal's own key."""
    if key is None or key.key_source == KeySource.PLATFORM:
        return
    status = rejected_status(error)
    if status is None:
        return
    logger.warning("provider_key_rejected", provider=key.provider, key_source=key.key_source.value,
                   status_code=status, last_four=key.last_four)
    raise ProviderKeyRejected(key.provider, status, key.key_source) from error


__all__ = [
    "BASE_URL_PROVIDERS",
    "KNOWN_PROVIDERS",
    "KeySource",
    "ModelPrice",
    "PROVIDER_LABELS",
    "ProviderKeyDocument",
    "ProviderKeyError",
    "ProviderKeyRefused",
    "ProviderKeyRejected",
    "ResolvedProviderKey",
    "is_provider_credential",
    "key_status",
    "platform_allowance_refused",
    "platform_fallback_allowed",
    "platform_key_value",
    "provider_credential_id",
    "provider_requires_api_key",
    "raise_if_key_rejected",
    "rejected_status",
    "resolve_provider_key",
    "tenant_bound_process",
    "validate_base_url",
]
