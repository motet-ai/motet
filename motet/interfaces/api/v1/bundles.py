"""
Motet - Bundle Secrets and Credential Space API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    The values an admin sets on an installed bundle, and its credential
    space in one tenant's vault. A bundle's manifest declares its secrets
    (``secrets:``: name, description, required); this API sets, replaces
    and clears them, one tenant at a time, and lists each one's status
    (set or not, when, by whom, its last four characters), never its
    value. A bundle with a required secret unset needs setup. The space's
    other rows (values the bundle's own code stored, per tenant or per
    user) can be removed one by one; the vault API lists them.

Dependencies:
    - fastapi: the router
    - motet.core.bundles.credential_space: status, set, clear, remove
    - motet.core.bundles.registry_views: the catalog of the version the tenant runs
    - motet.interfaces.api.v1.vault: the API's vault service
    - motet.interfaces.api.shared.auth: get_authenticated_principal, require_tenant_admin

Usage:
    GET    /api/v1/bundles/{bundle_id}/secrets?tenant_id=acme
    PUT    /api/v1/bundles/{bundle_id}/secrets/{name}   {"value": "..."}
    DELETE /api/v1/bundles/{bundle_id}/secrets/{name}
    DELETE /api/v1/bundles/{bundle_id}/credentials/{credential_id}

Notes:
    - A tenant's admin acts for its own tenant; an admin of the platform
      tenant names any tenant with ``tenant_id`` (its own when omitted).
    - Only a secret the installed version's manifest declares may be set or
      cleared; the bundle must be installed for the tenant (404 otherwise).
    - Each set, replace, clear and remove is an audit row (who, when,
      bundle, name; never the value).
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
import asyncio
from typing import Any, Dict, List, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..shared.auth import get_authenticated_principal, require_tenant_admin
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/bundles", tags=["bundles"])

MAX_SECRET_LENGTH = 16384


class SecretStatus(BaseModel):
    """One secret a bundle's manifest declares, and whether this tenant has set it (never its value)."""

    name: str = Field(..., description="The secret's name in the manifest", json_schema_extra={"example": "api_key"})
    description: str = Field("", description="What the admin is asked for",
                             json_schema_extra={"example": "The CRM API key"})
    required: bool = Field(False, description="Whether the bundle needs it set", json_schema_extra={"example": True})
    set: bool = Field(False, description="Whether this tenant has set it", json_schema_extra={"example": True})
    set_at: Optional[str] = Field(None, description="When it was last set (ISO 8601, UTC)",
                                  json_schema_extra={"example": "2026-10-08T09:12:00"})
    set_by: Optional[str] = Field(None, description="Who last set it", json_schema_extra={"example": "acme-admin"})
    last_four: Optional[str] = Field(None, description="The last four characters of a value of eight or more",
                                     json_schema_extra={"example": "9f3a"})


class BundleSecretsResponse(BaseModel):
    """A bundle's declared secrets in one tenant, and whether it needs setup."""

    bundle_id: str = Field(..., description="The bundle", json_schema_extra={"example": "langfuse-cms"})
    tenant_id: str = Field(..., description="The tenant the status is for", json_schema_extra={"example": "acme"})
    needs_setup: bool = Field(..., description="True when a required secret is not set",
                              json_schema_extra={"example": True})
    missing: List[str] = Field(default_factory=list, description="The required secrets that are not set",
                               json_schema_extra={"example": ["public_key"]})
    secrets: List[SecretStatus] = Field(default_factory=list, description="Each declared secret's status")


class SetSecretRequest(BaseModel):
    """The value to store for one declared secret."""

    value: str = Field(..., min_length=1, max_length=MAX_SECRET_LENGTH, description="The secret's value",
                       json_schema_extra={"example": "pk-lf-0000"})


class RemovedResponse(BaseModel):
    """Whether a secret or a row was removed."""

    removed: bool = Field(..., description="True when a row was deleted", json_schema_extra={"example": True})
    bundle_id: str = Field(..., description="The bundle", json_schema_extra={"example": "crm"})
    tenant_id: str = Field(..., description="The tenant", json_schema_extra={"example": "acme"})
    credential_id: str = Field(..., description="The vault id removed", json_schema_extra={"example": "bundle:crm:api_key"})


_ADMIN_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    401: {"description": "Missing or invalid token"},
    403: {"description": "Not the tenant's admin (tenant-admin), or another tenant named by a tenant's admin"},
    404: {"description": "The bundle is not installed for the tenant, or the secret is not declared"},
}


def _scope(principal: Principal, tenant_id: Optional[str]) -> str:
    """The tenant this request acts for: a tenant's admin its own, a platform admin the one named (or its own)."""
    return require_tenant_admin(principal, normalize_tenant_id(tenant_id) or None)


def _vault() -> Any:
    from .vault import get_vault_service

    return get_vault_service()


def _declared(tenant_id: str, bundle_id: str) -> List[Dict[str, Any]]:
    """The secrets the version of ``bundle_id`` that ``tenant_id`` runs declares; 404 when it runs none."""
    from motet.core.bundles import registry_views
    from motet.core.distributed.redis_manager import get_sync_redis_client

    catalog = registry_views.catalog(get_sync_redis_client(), bundle_id, tenant_id)
    if catalog is None:
        raise HTTPException(status_code=404, detail=f"Bundle '{bundle_id}' is not installed for tenant '{tenant_id}'")
    return list(catalog.get("secrets") or [])


def _secret_declared(declared: List[Dict[str, Any]], bundle_id: str, name: str) -> None:
    if not any(entry.get("name") == name for entry in declared):
        raise HTTPException(status_code=404, detail=f"Bundle '{bundle_id}' declares no secret '{name}'")


def _status(tenant_id: str, bundle_id: str, declared: List[Dict[str, Any]]) -> BundleSecretsResponse:
    from motet.core.bundles import credential_space as spaces

    vault = _vault()
    statuses = spaces.secret_status(vault, tenant_id, bundle_id, declared)
    missing = [s["name"] for s in statuses if s["required"] and not s["set"]]
    return BundleSecretsResponse(bundle_id=bundle_id, tenant_id=tenant_id, needs_setup=bool(missing),
                                 missing=missing, secrets=[SecretStatus(**s) for s in statuses])


@router.get("/{bundle_id}/secrets", response_model=BundleSecretsResponse,
            responses={200: {"description": "Each declared secret's status"}, **_ADMIN_RESPONSES})
async def list_bundle_secrets(
    bundle_id: str,
    tenant_id: Optional[str] = Query(None, description="The tenant; a platform admin may name any"),
    principal: Principal = Depends(get_authenticated_principal),
) -> BundleSecretsResponse:
    """The secrets the bundle's manifest declares, each set or not in the tenant (never a value), and whether it needs setup."""
    scope = _scope(principal, tenant_id)
    declared = await asyncio.to_thread(_declared, scope, bundle_id)
    return await asyncio.to_thread(_status, scope, bundle_id, declared)


@router.put("/{bundle_id}/secrets/{name}", response_model=BundleSecretsResponse,
            responses={200: {"description": "Stored; the bundle's secret status after the change"},
                       500: {"description": "The vault did not store it"}, **_ADMIN_RESPONSES})
async def set_bundle_secret(
    bundle_id: str,
    name: str,
    body: SetSecretRequest,
    tenant_id: Optional[str] = Query(None, description="The tenant; a platform admin may name any"),
    principal: Principal = Depends(get_authenticated_principal),
) -> BundleSecretsResponse:
    """Set or replace one declared secret for the tenant; the value is stored in the bundle's space and never returned."""
    from motet.core.bundles import credential_space as spaces

    scope = _scope(principal, tenant_id)
    declared = await asyncio.to_thread(_declared, scope, bundle_id)
    _secret_declared(declared, bundle_id, name)
    stored = await asyncio.to_thread(spaces.set_secret, _vault(), scope, bundle_id, name, body.value,
                                     actor=principal.id)
    if not stored:
        logger.error("bundle_secret_store_failed", bundle_id=bundle_id, secret=name, tenant_id=scope,
                     actor=principal.id)
        raise HTTPException(status_code=500, detail="The vault did not store the secret")
    return await asyncio.to_thread(_status, scope, bundle_id, declared)


@router.delete("/{bundle_id}/secrets/{name}", response_model=BundleSecretsResponse,
               responses={200: {"description": "Cleared (or was not set); the status after"}, **_ADMIN_RESPONSES})
async def clear_bundle_secret(
    bundle_id: str,
    name: str,
    tenant_id: Optional[str] = Query(None, description="The tenant; a platform admin may name any"),
    principal: Principal = Depends(get_authenticated_principal),
) -> BundleSecretsResponse:
    """Clear one declared secret for the tenant; a required one leaves the bundle needing setup."""
    from motet.core.bundles import credential_space as spaces

    scope = _scope(principal, tenant_id)
    declared = await asyncio.to_thread(_declared, scope, bundle_id)
    _secret_declared(declared, bundle_id, name)
    await asyncio.to_thread(spaces.clear_secret, _vault(), scope, bundle_id, name, actor=principal.id)
    return await asyncio.to_thread(_status, scope, bundle_id, declared)


@router.delete("/{bundle_id}/credentials/{credential_id}", response_model=RemovedResponse,
               responses={200: {"description": "Removed, or nothing was there"},
                          400: {"description": "The id is not in this bundle's space"}, **_ADMIN_RESPONSES})
async def remove_bundle_credential(
    bundle_id: str,
    credential_id: str,
    tenant_id: Optional[str] = Query(None, description="The tenant; a platform admin may name any"),
    principal: Principal = Depends(get_authenticated_principal),
) -> RemovedResponse:
    """Remove one row of the bundle's credential space in the tenant (the Vault page's remove)."""
    from motet_sdk.bundle_credentials import bundle_of_credential

    from motet.core.bundles import credential_space as spaces

    scope = _scope(principal, tenant_id)
    if bundle_of_credential(credential_id) != bundle_id:
        raise HTTPException(status_code=400, detail=f"'{credential_id}' is not in bundle '{bundle_id}''s space")
    removed = await asyncio.to_thread(spaces.remove_row, _vault(), scope, bundle_id, credential_id,
                                      actor=principal.id)
    return RemovedResponse(removed=removed, bundle_id=bundle_id, tenant_id=scope, credential_id=credential_id)


def needs_setup(tenant_id: Optional[str], bundle_id: str, catalog: Dict[str, Any]) -> Dict[str, Any]:
    """``{needs_setup, missing_secrets}`` for one bundle in one tenant (the deploy listing's fields)."""
    from motet.core.bundles import credential_space as spaces

    declared = list((catalog or {}).get("secrets") or [])
    if not tenant_id or not any(entry.get("required") for entry in declared):
        return {"needs_setup": False, "missing_secrets": []}
    try:
        missing = spaces.missing_required(_vault(), tenant_id, bundle_id, declared)
    except Exception as exc:
        logger.error("bundle_needs_setup_unreadable", bundle_id=bundle_id, tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return {"needs_setup": None, "missing_secrets": []}
    return {"needs_setup": bool(missing), "missing_secrets": missing}


__all__ = ["needs_setup", "router"]
