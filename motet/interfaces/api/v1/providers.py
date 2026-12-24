"""
Motet - Providers API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    An organization's model provider keys: per provider, whose key a call
    would use (the organization's own, the platform's, or none), the own
    key's last four characters, endpoint, organization and project, when it
    was set and last tested, and the prices it declares. Admins set,
    replace, test and remove their organization's keys; a key is stored
    only after a validation call to the provider passes, and is never
    returned. A platform admin names another tenant with ``tenant_id``.

Dependencies:
    - fastapi: router, auth dependency
    - motet.core.models.provider_key_store: set, read, check and remove keys
    - motet.core.models.provider_keys: the key document, ``key_status``
    - motet.core.workers.global_invoker: the seat check for keys with their own endpoint

Usage:
    GET    /api/v1/providers                      per provider status (tenant_id for a platform admin)
    GET    /api/v1/providers/summary              one line per tenant (platform admin)
    GET    /api/v1/providers/policy               the default, a tenant's override and its effective policy
    PUT    /api/v1/providers/policy               the platform default (platform admin)
    PUT    /api/v1/providers/{provider}/key       set or replace (validated first)
    POST   /api/v1/providers/{provider}/test      run the validation call again
    DELETE /api/v1/providers/{provider}/key       remove

Notes:
    - A key with its own ``base_url`` is checked on the tenant's own worker
      seat (``core.provider_key_check``), never from the API.
    - Setting, replacing, testing and removing are audit rows; never the key.
    - The provider policy (who may use the platform's keys, the allowance on
      platform-paid spend, the markup) is the platform's: platform admins set
      the default here and a tenant's override under
      ``/api/v1/tenants/{id}/provider-policy``; a tenant's admin may only
      tighten its own providers to "own key only".
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from motet.core.models.provider_keys import ModelPrice
from motet.core.models.provider_policy import Allowance, EffectivePolicy, PolicyDocument
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal, is_platform_admin, require_tenant_admin
from motet.core.distributed.tenant_keys import is_platform_tenant_id, normalize_tenant_id

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/providers", tags=["providers"])


class OwnKey(BaseModel):
    """The organization's own key for a provider (never the key itself)."""

    last_four: str = Field(..., description="The key's last four characters", json_schema_extra={"example": "a1b2"})
    base_url: Optional[str] = Field(None, description="The key's own OpenAI-compatible endpoint, when it has one",
                                    json_schema_extra={"example": "https://gateway.example.com/v1"})
    organization: Optional[str] = Field(None, description="Provider organization id", json_schema_extra={"example": "org-123"})
    project: Optional[str] = Field(None, description="Provider project id", json_schema_extra={"example": "proj_123"})
    set_at: Optional[str] = Field(None, description="When it was set (ISO 8601)", json_schema_extra={"example": "2026-10-08T12:00:00Z"})
    set_by: Optional[str] = Field(None, description="Who set it", json_schema_extra={"example": "admin@acme"})
    tested_at: Optional[str] = Field(None, description="When it last passed a validation call",
                                     json_schema_extra={"example": "2026-10-08T12:00:00Z"})
    models: Dict[str, ModelPrice] = Field(default_factory=dict, description="Prices the key declares, by model id",
                                          json_schema_extra={"example": {"my-llama": {"input_per_mtok": 0.2, "output_per_mtok": 0.6}}})
    unpriced_models: List[str] = Field(default_factory=list,
                                       description="Models the key's endpoint listed with neither a catalog nor a declared price",
                                       json_schema_extra={"example": ["my-llama-70b"]})


class ProviderStatus(BaseModel):
    """One provider for one organization."""

    provider: str = Field(..., description="Provider id", json_schema_extra={"example": "openai"})
    label: str = Field(..., description="Display name", json_schema_extra={"example": "OpenAI"})
    key_source: Optional[str] = Field(None, description="Whose key a call would use: tenant, platform, or null (none)",
                                      json_schema_extra={"example": "tenant"})
    refusal: Optional[str] = Field(None, description="Why a call would have no key (no_key, platform_not_allowed, ...)",
                                   json_schema_extra={"example": None})
    own_key: Optional[OwnKey] = Field(None, description="The organization's own key, when set")
    platform_fallback: bool = Field(..., description="Whether the platform's key may be used when the organization has none",
                                    json_schema_extra={"example": True})
    platform_allowed: bool = Field(True, description="Whether the platform's terms allow its key, before the "
                                                     "organization's own tightening", json_schema_extra={"example": True})
    own_key_only: bool = Field(False, description="Whether the organization chose to use only its own key",
                               json_schema_extra={"example": False})
    endpoint_allowed: bool = Field(..., description="Whether a key for this provider may carry its own endpoint",
                                   json_schema_extra={"example": True})


class ProvidersResponse(BaseModel):
    """Every provider for one organization, and the platform's terms for its calls."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    providers: List[ProviderStatus] = Field(default_factory=list, description="One row per provider")
    allowance: Optional[Allowance] = Field(None, description="The allowance on spend the platform's keys pay, if any")
    allowance_used_usd: float = Field(0.0, description="Platform-key spend counted against the allowance this period",
                                      json_schema_extra={"example": 12.5})
    markup_pct: float = Field(0.0, description="Percent over cost platform-key spend is billed at",
                              json_schema_extra={"example": 0.0})
    policy_editable: bool = Field(False, description="Whether the caller may edit the platform's terms (a platform admin)",
                                  json_schema_extra={"example": False})


class PolicyResponse(BaseModel):
    """The platform default, an organization's override and the policy that applies to it."""

    tenant_id: Optional[str] = Field(None, description="The organization; null for the platform default alone",
                                     json_schema_extra={"example": "acme"})
    default: PolicyDocument = Field(..., description="The platform default every organization inherits")
    override: Optional[PolicyDocument] = Field(None, description="The organization's own row, when it has one")
    effective: EffectivePolicy = Field(..., description="What applies to the organization's calls")
    allowance_used_usd: float = Field(0.0, description="Platform-key spend counted against the allowance this period",
                                      json_schema_extra={"example": 12.5})


class SetKeyRequest(BaseModel):
    """A provider key to check and store."""

    api_key: str = Field(..., min_length=1, description="The provider API key", json_schema_extra={"example": "sk-..."})
    base_url: Optional[str] = Field(None, description="An OpenAI-compatible endpoint to call instead of the provider's (https, public)",
                                    json_schema_extra={"example": "https://gateway.example.com/v1"})
    organization: Optional[str] = Field(None, description="Provider organization id", json_schema_extra={"example": "org-123"})
    project: Optional[str] = Field(None, description="Provider project id", json_schema_extra={"example": "proj_123"})
    models: Dict[str, ModelPrice] = Field(default_factory=dict,
                                          description="Prices for models the catalog does not price as this organization pays",
                                          json_schema_extra={"example": {"my-llama": {"input_per_mtok": 0.2, "output_per_mtok": 0.6}}})


class KeyCheckResponse(BaseModel):
    """The validation call's outcome and the provider's status after it."""

    ok: bool = Field(..., description="True when the provider accepted the key", json_schema_extra={"example": True})
    message: str = Field(..., description="What the provider answered", json_schema_extra={"example": "OpenAI accepted the key"})
    status: Optional[ProviderStatus] = Field(None, description="The provider's status after the change")


class TenantProviderSummary(BaseModel):
    """One organization's providers in one line."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    own_keys: List[str] = Field(default_factory=list, description="Providers it brings its own key for",
                                json_schema_extra={"example": ["openai"]})
    platform: List[str] = Field(default_factory=list, description="Providers its calls use the platform's key for",
                                json_schema_extra={"example": ["anthropic"]})
    summary: str = Field(..., description="The line Manage shows",
                         json_schema_extra={"example": "own keys: OpenAI; platform: Anthropic, allowance $12.00 of $25.00"})


class SummaryResponse(BaseModel):
    """Every organization's provider line."""

    tenants: List[TenantProviderSummary] = Field(default_factory=list, description="One line per organization")


_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    401: {"description": "Missing or invalid token"},
    403: {"description": "Not the tenant's admin (tenant-admin), or another tenant named by a tenant's admin"},
}


def _scope(principal: Principal, tenant_id: Optional[str]) -> str:
    """The tenant this request acts for: a tenant's admin its own, a platform admin the one named (or its own)."""
    return require_tenant_admin(principal, normalize_tenant_id(tenant_id) or None)


def _vault() -> Any:
    from .vault import get_vault_service

    return get_vault_service()


def _reader() -> Any:
    """A vault client over the API's vault service for the resolver's reads (no in-process copy)."""
    from motet.core.security.vault_client import VaultClient, VaultClientConfig

    return VaultClient(VaultClientConfig(enable_caching=False, max_retries=1), vault_service=_vault())


def _provider(provider: str) -> str:
    from motet.core.models.provider_key_store import known_provider

    try:
        return known_provider(provider)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


def _status(tenant_id: str, provider: str, doc: Any = None, *, read: bool = True,
            policy: Optional[EffectivePolicy] = None) -> ProviderStatus:
    from motet.core.models.provider_key_store import read_key
    from motet.core.models.provider_keys import BASE_URL_PROVIDERS, PROVIDER_LABELS, key_status
    from motet.core.models.provider_policy import effective_policy

    if read:
        doc = read_key(_vault(), tenant_id, provider)
    policy = policy or effective_policy(tenant_id)
    source, refusal = key_status(tenant_id=tenant_id, provider=provider, vault_client=_reader())
    own = None
    if doc is not None:
        own = OwnKey(last_four=doc.last_four, base_url=doc.base_url, organization=doc.organization, project=doc.project,
                     set_at=doc.set_at, set_by=doc.set_by, tested_at=doc.tested_at, models=dict(doc.models),
                     unpriced_models=list(doc.unpriced_models))
    return ProviderStatus(
        provider=provider, label=PROVIDER_LABELS.get(provider, provider),
        key_source=source.value if source is not None else None, refusal=refusal, own_key=own,
        platform_fallback=policy.allows(provider),
        platform_allowed=policy.platform_fallback.get(provider, True),
        own_key_only=provider in policy.own_keys_only,
        endpoint_allowed=provider in BASE_URL_PROVIDERS,
    )


def _all(tenant_id: str, *, editable: bool = False) -> ProvidersResponse:
    from motet.core.models.provider_key_store import read_keys
    from motet.core.models.provider_keys import KNOWN_PROVIDERS
    from motet.core.models.provider_policy import allowance_used, effective_policy

    docs = read_keys(_vault(), tenant_id)
    policy = effective_policy(tenant_id)
    return ProvidersResponse(
        tenant_id=tenant_id,
        providers=[_status(tenant_id, provider, docs.get(provider), read=False, policy=policy)
                   for provider in KNOWN_PROVIDERS],
        allowance=policy.allowance, allowance_used_usd=allowance_used(tenant_id, policy.allowance),
        markup_pct=policy.markup_pct, policy_editable=editable,
    )


def _policy_names() -> Tuple[str, ...]:
    """The names a policy may hold terms for: the providers, and the operator's model endpoints."""
    from motet.core.models.endpoint_store import operator_endpoints
    from motet.core.models.provider_keys import KNOWN_PROVIDERS

    return KNOWN_PROVIDERS + tuple(e.name for e in operator_endpoints().endpoints)


def _policy(tenant_id: Optional[str]) -> PolicyResponse:
    from motet.core.models.provider_policy import (
        DEFAULT_OWNER, SHIPPING_DEFAULT, allowance_used, get_provider_policy_record, record_effective,
    )

    record = get_provider_policy_record()
    default = record.get(DEFAULT_OWNER) or SHIPPING_DEFAULT
    owner = tenant_id if tenant_id and tenant_id != DEFAULT_OWNER else None
    effective = record_effective(record, owner)
    return PolicyResponse(
        tenant_id=owner, default=default, override=record.get(owner) if owner else None, effective=effective,
        allowance_used_usd=allowance_used(owner, effective.allowance) if owner else 0.0,
    )


def set_tenant_policy(principal: Principal, tenant_id: str, body: PolicyDocument) -> PolicyResponse:
    """A tenant's override: every field for a platform admin; only ``own_keys_only`` for the tenant's own admin."""
    from motet.core.models.provider_policy import get_provider_policy_record, write_policy

    from motet.core.models.provider_policy import DEFAULT_OWNER

    scope = _scope(principal, tenant_id)
    if scope == DEFAULT_OWNER:
        raise HTTPException(status_code=400, detail="The platform's row is the default: set it with "
                                                    "PUT /api/v1/providers/policy")
    names = _policy_names()
    unknown = [p for p in list(body.providers) + list(body.own_keys_only) if p not in names]
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown provider(s): {', '.join(sorted(set(unknown)))}")
    if is_platform_admin(principal):
        doc = body
    else:
        if not body.platform_layer().is_empty():
            raise HTTPException(status_code=403, detail="An organization's admin may only choose providers to use its "
                                                        "own key only (own_keys_only); the platform sets the rest")
        current = get_provider_policy_record().get(scope) or PolicyDocument()
        doc = current.model_copy(update={"own_keys_only": sorted({p.lower() for p in body.own_keys_only})})
    write_policy(scope, doc, actor=principal.id)
    return _policy(scope)


def clear_tenant_policy(principal: Principal, tenant_id: str) -> PolicyResponse:
    """Drop a tenant's platform terms so it inherits the default again (platform admins; its own tightening kept)."""
    from motet.core.models.provider_policy import clear_policy

    from motet.core.models.provider_policy import DEFAULT_OWNER

    scope = _scope(principal, tenant_id)
    if not is_platform_admin(principal):
        raise HTTPException(status_code=403, detail="Only a platform admin sets an organization's platform terms")
    if scope == DEFAULT_OWNER:
        raise HTTPException(status_code=400, detail="The platform's row is the default; it is not cleared")
    clear_policy(scope, actor=principal.id)
    return _policy(scope)


def _seat_check(tenant_id: str, provider: str) -> Any:
    """Run ``core.provider_key_check`` on the tenant's own worker seat and return its ``KeyCheck``."""
    import uuid

    from motet.core.commands.builtin.model import provider_key_check
    from motet.core.commands.command_data_classes import ProviderKeyCheckData
    from motet.core.security.user_grant_dispatch import tenant_service_principal
    from motet.core.models.provider_key_check import KeyCheck
    from motet.core.workers import global_invoker

    if is_platform_tenant_id(tenant_id):
        # No seat ever runs for ``platform``, so a key it lends must call the provider's own endpoint.
        return KeyCheck(False, "The platform's keys use the provider's own endpoint; it has no seat to check another")
    command = provider_key_check(
        task_id=f"provider-key-check-{uuid.uuid4().hex[:12]}", conversation_id="", tenant_id=tenant_id,
        principal_id=tenant_service_principal(tenant_id), project_id="default",
        data=ProviderKeyCheckData(provider=provider),
    )
    envelope = global_invoker.execute_command(command)
    inner = envelope.get("result") if isinstance(envelope, dict) else None
    inner = inner if isinstance(inner, dict) else (envelope if isinstance(envelope, dict) else {})
    if (envelope or {}).get("status") == "error" or inner.get("status") == "error":
        error = inner.get("error") or (envelope or {}).get("error")
        message = error.get("message") if isinstance(error, dict) else str(error or "the check did not run")
        return KeyCheck(False, f"The organization's seat could not check the key: {message}")
    data = inner.get("data") if isinstance(inner.get("data"), dict) else inner
    return KeyCheck(bool(data.get("ok")), str(data.get("message") or ""), data.get("status_code"),
                    tuple(data.get("models") or ()))


@router.get("", response_model=ProvidersResponse,
            responses={200: {"description": "Every provider's status for the organization"}, **_RESPONSES})
async def list_providers(
    tenant_id: Optional[str] = Query(None, description="The organization; a platform admin may name any"),
    principal: Principal = Depends(get_authenticated_principal),
) -> ProvidersResponse:
    """Per provider: whose key a call would use, the organization's own key (last four, endpoint, when set and tested), whether the platform's key may be used."""
    scope = _scope(principal, tenant_id)
    return await asyncio.to_thread(_all, scope, editable=is_platform_admin(principal))


@router.get("/policy", response_model=PolicyResponse,
            responses={200: {"description": "The default, the organization's override and its effective policy"},
                       **_RESPONSES})
async def get_provider_policy(
    tenant_id: Optional[str] = Query(None, description="The organization; a platform admin may name any, or "
                                                       "'platform' for the default alone"),
    principal: Principal = Depends(get_authenticated_principal),
) -> PolicyResponse:
    """The platform default, the organization's override (if any) and the policy its calls run under."""
    if is_platform_admin(principal) and normalize_tenant_id(tenant_id) in ("", "platform"):
        return await asyncio.to_thread(_policy, None)
    scope = _scope(principal, tenant_id)
    return await asyncio.to_thread(_policy, scope)


@router.put("/policy", response_model=PolicyResponse,
            responses={200: {"description": "The default after the change"},
                       400: {"description": "Unknown provider, or own_keys_only on the default"}, **_RESPONSES})
async def set_default_provider_policy(
    body: PolicyDocument,
    principal: Principal = Depends(get_authenticated_principal),
) -> PolicyResponse:
    """Set the platform default every organization without its own terms inherits (platform admins)."""
    from motet.core.models.provider_policy import DEFAULT_OWNER, write_policy

    if not is_platform_admin(principal):
        raise HTTPException(status_code=403, detail="Only a platform admin sets the default provider policy")
    if body.own_keys_only:
        raise HTTPException(status_code=400, detail="own_keys_only is an organization's own choice, not a default")
    names = _policy_names()
    unknown = [p for p in body.providers if p not in names]
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown provider(s): {', '.join(sorted(unknown))}")
    await asyncio.to_thread(write_policy, DEFAULT_OWNER, body, actor=principal.id)
    return await asyncio.to_thread(_policy, None)


@router.get("/summary", response_model=SummaryResponse,
            responses={200: {"description": "One line per organization"}, **_RESPONSES})
async def provider_summary(principal: Principal = Depends(get_authenticated_principal)) -> SummaryResponse:
    """One line per organization: the providers it brings its own key for and those it uses the platform's for (platform admins)."""
    if not is_platform_admin(principal):
        raise HTTPException(status_code=403, detail="The provider summary of every tenant is for platform admins")
    return await asyncio.to_thread(_summary)


def _summary() -> SummaryResponse:
    from motet.core.models.provider_key_store import providers_with_keys
    from motet.core.models.provider_keys import KNOWN_PROVIDERS, PROVIDER_LABELS, key_status
    from motet.core.models.provider_policy import allowance_used, effective_policy
    from motet.core.tenancy.tenant_registry import TenantRegistry

    vault = _vault()
    lines: List[TenantProviderSummary] = []
    for tenant in sorted(t.id for t in TenantRegistry().list_tenants()):
        own = list(providers_with_keys(vault, tenant))
        reader = _reader()
        platform = [p for p in KNOWN_PROVIDERS if p not in own
                    and key_status(tenant_id=tenant, provider=p, vault_client=reader)[0] is not None]
        parts = []
        if own:
            parts.append("own keys: " + ", ".join(PROVIDER_LABELS[p] for p in own))
        if platform:
            line = "platform: " + ", ".join(PROVIDER_LABELS[p] for p in platform)
            policy = effective_policy(tenant)
            if policy.allowance is not None:
                line += (f", allowance ${allowance_used(tenant, policy.allowance):.2f} of "
                         f"${policy.allowance.usd:.2f}")
            parts.append(line)
        lines.append(TenantProviderSummary(tenant_id=tenant, own_keys=own, platform=platform,
                                           summary="; ".join(parts) or "no provider keys"))
    return SummaryResponse(tenants=lines)


@router.put("/{provider}/key", response_model=KeyCheckResponse,
            responses={200: {"description": "Checked and stored (ok true), or refused by the provider and not stored "
                                            "(ok false)"},
                       400: {"description": "The endpoint is refused"}, 404: {"description": "Unknown provider"},
                       **_RESPONSES})
async def set_provider_key(
    provider: str,
    body: SetKeyRequest,
    tenant_id: Optional[str] = Query(None, description="The organization; a platform admin may name any"),
    principal: Principal = Depends(get_authenticated_principal),
) -> KeyCheckResponse:
    """Check the key with one call to the provider (from the organization's seat when it has its own endpoint) and store it only when the provider accepts it."""
    from motet.core.models.provider_key_store import endpoint_problem, set_key
    from motet.core.models.provider_keys import ProviderKeyDocument

    scope = _scope(principal, tenant_id)
    name = _provider(provider)
    try:
        doc = ProviderKeyDocument(api_key=body.api_key, base_url=body.base_url, organization=body.organization,
                                  project=body.project, models=body.models)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    problem = await asyncio.to_thread(endpoint_problem, name, doc)
    if problem:
        raise HTTPException(status_code=400, detail=f"The endpoint is refused: {problem}")
    result = await asyncio.to_thread(set_key, _vault(), scope, name, doc, actor=principal.id, seat_check=_seat_check)
    status = await asyncio.to_thread(_status, scope, name)
    return KeyCheckResponse(ok=result.ok, message=result.message, status=status)


@router.post("/{provider}/test", response_model=KeyCheckResponse,
             responses={200: {"description": "The validation call's outcome"}, 404: {"description": "Unknown provider"},
                        **_RESPONSES})
async def test_provider_key(
    provider: str,
    tenant_id: Optional[str] = Query(None, description="The organization; a platform admin may name any"),
    principal: Principal = Depends(get_authenticated_principal),
) -> KeyCheckResponse:
    """Run the validation call on the organization's stored key again; a pass records when it was tested."""
    from motet.core.models.provider_key_store import check_stored_key

    scope = _scope(principal, tenant_id)
    name = _provider(provider)
    result = await asyncio.to_thread(check_stored_key, _vault(), scope, name, actor=principal.id,
                                     seat_check=_seat_check)
    status = await asyncio.to_thread(_status, scope, name)
    return KeyCheckResponse(ok=result.ok, message=result.message, status=status)


@router.delete("/{provider}/key", response_model=ProviderStatus,
               responses={200: {"description": "Removed (or was not set); the provider's status after"},
                          404: {"description": "Unknown provider"}, **_RESPONSES})
async def remove_provider_key(
    provider: str,
    tenant_id: Optional[str] = Query(None, description="The organization; a platform admin may name any"),
    principal: Principal = Depends(get_authenticated_principal),
) -> ProviderStatus:
    """Remove the organization's key; its calls then use the platform's key when its policy allows, or have none."""
    from motet.core.models.provider_key_store import remove_key

    scope = _scope(principal, tenant_id)
    name = _provider(provider)
    await asyncio.to_thread(remove_key, _vault(), scope, name, actor=principal.id)
    return await asyncio.to_thread(_status, scope, name)


__all__ = ["router"]
