"""
Motet - Models API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Models API for the Motet distributed framework.
    Provides REST API endpoint for listing available language models,
    including whose key a call to each would use (the caller's
    organization's own, the platform's, or none).

Dependencies:
    - fastapi: Web framework for REST API
    - motet.core.models: Model registry, specifications, and the provider key resolver
    - motet.core.security.auth: Optional principal extraction for the caller's organization

Usage:
    from motet.interfaces.api.v1.models import router
    
    # Include in FastAPI app
    app.include_router(router)

Notes:
    - List endpoint is metadata-only and does not require authentication
    - ``key_source`` comes from the provider key resolver for the caller's
      organization (signed out: the platform's key only), so the chat
      picker matches what a call would do
    - List responses never include secret values
"""

import asyncio
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
import structlog

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal, require_tenant_admin
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/models", tags=["models"])


class ModelInfo(BaseModel):
    """Model information."""
    provider: str = Field(..., description="Model provider", json_schema_extra={"example": "openai"})
    name: str = Field(..., description="Model selection key (use in model_name)", json_schema_extra={"example": "gpt-4o-mini"})
    model_id: str = Field(..., description="Unique model id for UI keys (same as name)", json_schema_extra={"example": "gpt-4o-mini"})
    display_name: str = Field(
        ...,
        description='User-friendly model display name for UI (e.g., "GPT-4o Mini").',
        json_schema_extra={"example": "GPT-4o Mini"},
    )
    capabilities: List[str] = Field(..., description="Model capabilities", json_schema_extra={"example": ["chat", "streaming", "function_calling"]})
    max_output_tokens: int = Field(..., description="Maximum output tokens", json_schema_extra={"example": 4096})
    supported_adapters: List[str] = Field(
        ...,
        description="Supported adapter/protocol names for this model.",
        json_schema_extra={"example": ["responses", "chat_completions"]},
    )
    default_adapter: str = Field(
        ...,
        description="Default adapter/protocol for this model.",
        json_schema_extra={"example": "responses"},
    )
    supported_builtin_tools: List[str] = Field(
        default_factory=list,
        description="Supported provider-native built-in tool names for this model.",
        json_schema_extra={"example": ["openai.web_search"]},
    )
    requires_api_key: bool = Field(
        ...,
        description="Whether this provider needs a cloud API key before the model can be called.",
        json_schema_extra={"example": True},
    )
    has_api_key: bool = Field(
        ...,
        description="Whether a call to this model would have a key: the organization's own or the platform's. Always false for providers that do not use a cloud key.",
        json_schema_extra={"example": True},
    )
    key_source: Optional[str] = Field(
        default=None,
        description="Whose key a call would use: 'tenant' (your organization's), 'platform', or null (no key, or none needed).",
        json_schema_extra={"example": "tenant"},
    )
    available: bool = Field(
        ...,
        description="Whether a call to this model can be served: it has the key it needs.",
        json_schema_extra={"example": True},
    )


class ModelProfileWrite(BaseModel):
    """Request body for creating/updating a model profile."""

    provider_defaults: Dict[str, Dict[str, Any]] = Field(
        default_factory=dict,
        description="Per-provider default overrides. Values must match ModelRouteOverride fields.",
        json_schema_extra={"example": {"openai": {"adapter": "chat_completions", "tools_enabled": False}}},
    )
    model_overrides: Dict[str, Dict[str, Dict[str, Any]]] = Field(
        default_factory=dict,
        description="Per-provider per-model overrides. Values must match ModelRouteOverride fields.",
        json_schema_extra={"example": {"openai": {"gpt-4o-mini": {"adapter": "responses", "tool_allowlist": ["openai.web_search"]}}}},
    )


@router.get(
    "",
    summary="List available models",
    description="Get list of all available language models with their capabilities and whose provider key a call would use",
    response_model=List[ModelInfo],
    response_description="List of available models"
)
async def list_models(
    request: Request,
    tenant_id: Optional[str] = Query(
        None, description="Whose keys to report: another organization, for a platform admin only",
        json_schema_extra={"example": "acme"},
    ),
):
    """
    List available models.
    
    Returns a list of all configured language models with their capabilities,
    providers, token limits, and whose provider key a call would use.
    
    This endpoint does not require authentication as it only provides
    metadata about available models, not access to them. When the caller
    is authenticated, ``key_source`` is for the caller's organization.
    
    Returns:
        List of model information dictionaries
    """
    try:
        from motet.core.config import get_config
        from motet.core.models.provider_keys import key_status, provider_requires_api_key
        from motet.core.security.auth import extract_principal
        from ....core.models.registry import MODEL_REGISTRY, list_models_with_keys

        cfg = get_config()
        principal = extract_principal(cfg, request)
        own_tenant = (principal.tenant_id or None) if principal and principal.id else None
        principal_id = principal.id if principal and principal.id else None
        asked = normalize_tenant_id(tenant_id) or None
        if asked and asked != own_tenant:
            from motet.interfaces.api.shared.auth import is_platform_admin

            if not (principal and is_platform_admin(principal)):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                    detail="Only a platform admin may ask about another organization's keys")
            principal_id = None
        tenant_id = asked or own_tenant

        # Model endpoints are listed to a signed-in caller alone: they are one operator's or one
        # organization's servers, not Motet's public catalog.
        from motet.core.models.endpoint_store import visible_endpoints

        endpoint_sources: Dict[str, str] = {}
        if tenant_id:
            try:
                found = await asyncio.to_thread(visible_endpoints, tenant_id)
                endpoint_sources = {f.endpoint.name: f.key_source.value for f in found}
            except Exception as exc:
                logger.warning("model_endpoints_unlisted", tenant_id=tenant_id, error=str(exc), exc_info=True)

        source_by_provider: Dict[str, Optional[str]] = {}

        def key_source_for(provider: str) -> Optional[str]:
            if not provider_requires_api_key(provider):
                return None
            if provider not in source_by_provider:
                source, _reason = key_status(tenant_id=tenant_id, principal_id=principal_id, provider=provider, cfg=cfg)
                source_by_provider[provider] = source.value if source is not None else None
            return source_by_provider[provider]


        items = []
        for prov, registry_key, spec in list_models_with_keys(tenant_id=tenant_id):
            if prov in MODEL_REGISTRY:
                needs_key = provider_requires_api_key(prov)
                key_source = key_source_for(prov)
            elif prov in endpoint_sources:
                needs_key = False
                key_source = endpoint_sources[prov]
            else:
                continue
            # Use registry_key as name so aliases (e.g. claude-opus-4.8) have unique ids for UI keys.
            items.append({
                "provider": prov,
                "name": registry_key,
                "model_id": registry_key,
                "display_name": str(getattr(spec, "display_name", None) or spec.name),
                "capabilities": sorted(list(spec.capabilities)),
                "max_output_tokens": spec.max_output_tokens,
                "supported_adapters": list(getattr(spec, "supported_adapters", None) or []),
                "default_adapter": str(getattr(spec, "default_adapter", "") or ""),
                "supported_builtin_tools": list(getattr(spec, "supported_builtin_tools", None) or []),
                "requires_api_key": needs_key,
                "has_api_key": key_source is not None,
                "key_source": key_source,
                "available": not needs_key or key_source is not None,
            })
        return items
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to list models", error=str(e), exc_info=True)
        # Return empty list rather than error - allows graceful degradation
        return []


@router.get(
    "/profiles/{profile_name}",
    summary="Get model profile for current tenant",
    description="Fetch the Redis-backed model profile used for per-tenant/per-model routing and policy overrides.",
    response_description="Model profile document",
    responses={
        200: {"description": "Model profile"},
        401: {"description": "Authentication required"},
        404: {"description": "Profile not found"},
    },
)
async def get_model_profile(
    profile_name: str,
    principal: Principal = Depends(get_authenticated_principal),
):
    """
    Get the current tenant's model profile by name.

    Args:
        profile_name: Profile name (e.g., "default")
    """
    from motet.core.models.profiles import load_model_profile

    tenant_id = principal.tenant_id or ""
    profile = await load_model_profile(tenant_id=tenant_id, profile_name=profile_name)
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Model profile not found")
    return profile.model_dump()


@router.put(
    "/profiles/{profile_name}",
    summary="Create or update model profile for current tenant",
    description="Store the model profile that routes the organization's model calls. Needs tenant-admin of the tenant.",
    response_description="Updated model profile document",
    responses={
        200: {"description": "Model profile updated"},
        401: {"description": "Authentication required"},
        403: {"description": "Not the tenant's admin"},
    },
)
async def put_model_profile(
    profile_name: str,
    body: ModelProfileWrite,
    principal: Principal = Depends(get_authenticated_principal),
):
    """
    Create or update a model profile for the current tenant.

    Needs ``tenant-admin`` of the tenant: the profile routes every member's
    model calls.

    Notes:
        - ModelSpec gates what a model *can* do; profiles control what we *choose* to do for a tenant.
    """
    from motet.core.models.profiles import ModelProfile, ModelRouteOverride, store_model_profile

    tenant_id = require_tenant_admin(principal, None)

    provider_defaults = {
        prov: ModelRouteOverride.model_validate(v) for prov, v in (body.provider_defaults or {}).items()
    }
    model_overrides: Dict[str, Dict[str, ModelRouteOverride]] = {}
    for prov, by_model in (body.model_overrides or {}).items():
        model_overrides[prov] = {mn: ModelRouteOverride.model_validate(v) for mn, v in (by_model or {}).items()}

    profile = ModelProfile(
        name=profile_name,
        tenant_id=tenant_id,
        provider_defaults=provider_defaults,
        model_overrides=model_overrides,
    )
    await store_model_profile(profile=profile)
    return profile.model_dump()

