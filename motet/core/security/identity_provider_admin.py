"""
Motet - Changing an Organization's Identity Providers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    The three changes an organization's admin makes to its identity
    providers: add one, change one (its fields, or whether it is disabled)
    and delete one. Each checks what the record's shape rules cannot: the
    issuer is not the stack's own sign-in, the project is an active project
    of the organization, every surface is in its catalog, and a provider
    with a key endpoint has keys Motet can read right now. Each writes its
    Audit row first, so a change that cannot be recorded does not happen.

    A provider created with neither ``jwks_url`` nor ``public_keys`` gets
    its key endpoint from the issuer's OpenID configuration.

Dependencies:
    - motet.core.security.identity_providers: the record and its shape rules
    - motet.core.security.identity_provider_tokens: key discovery and the key fetch
    - motet.core.surfaces: the organization's surface catalog
    - motet.core.tenancy.tenant_catalog_record: the organization's projects
    - motet.core.audit.events: the Audit row for each change
    - motet.core.cost.budget_record: the projection a provider's spend limits ride

Usage:
    from motet.core.security.identity_provider_admin import create_provider

    provider = create_provider("acme", {"provider_id": "portal", "issuer": "https://login.acme.example",
                                        "audiences": ["portal"], "project_id": "support",
                                        "surfaces": ["partner_portal"]}, actor="user-1")

Notes:
    - Deleting needs the provider disabled first, so tokens stop before
      the record goes
    - Every change drops this process's cached reads; another API process
      reads the change within ``RECORD_CACHE_SECONDS``
    - A provider's spend limits are projected with the organization's
      budget, so each change projects it; the platform's reconcile repairs
      a projection that fails here
    - The people a provider signed in keep their conversations, files and
      accounts when it is deleted; the organization's admin removes a
      person's data through the privacy routes
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Mapping

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.security.identity_providers import (
    IdentityProvider,
    IdentityProviderInvalid,
    forget_providers,
    get_identity_provider_record,
    provider_from_fields,
    with_stamps,
)

logger = structlog.get_logger(__name__)

CREATED = "api.identity_provider_created"
CHANGED = "api.identity_provider_changed"
DELETED = "api.identity_provider_deleted"

#: What a change may set; ``provider_id`` is the record's name and never changes.
CHANGEABLE = frozenset({
    "issuer", "audiences", "audience_claim", "jwks_url", "public_keys", "project_id", "surfaces", "origins",
    "max_token_seconds", "name_claim", "daily_limit_usd", "monthly_limit_usd",
})


class IdentityProviderNotFound(Exception):
    """The organization has no provider with that id."""


def _audit(command_type: str, provider: IdentityProvider, actor: str, detail: str = "") -> None:
    """One Audit row for a change, written strictly first (raises when it cannot be)."""
    from motet.core.audit.events import record_api_action

    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": command_type,
        "task_id": f"identity_providers:{provider.provider_id}", "tenant_id": provider.tenant_id,
        "principal_id": actor, "project_id": provider.project_id,
        "detail": detail or f"issuer {provider.issuer}",
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }, strict=True)


def _with_discovered_keys(fields: Mapping[str, Any]) -> Dict[str, Any]:
    """``fields`` with ``jwks_url`` read from the issuer's OpenID configuration when it names no keys."""
    from motet.core.security.identity_provider_tokens import KeysUnavailable, discover_jwks_url

    given = dict(fields)
    if given.get("jwks_url") or given.get("public_keys"):
        return given
    issuer = str(given.get("issuer") or "").strip()
    if not issuer:
        raise IdentityProviderInvalid("issuer is required")
    try:
        given["jwks_url"] = discover_jwks_url(issuer)
    except KeysUnavailable as exc:
        raise IdentityProviderInvalid(
            f"the issuer's keys could not be discovered ({exc}); give jwks_url or public_keys"
        ) from exc
    return given


def _check_against_the_organization(provider: IdentityProvider) -> None:
    """What the shape rules cannot see: the stack's issuer, the project, the surfaces and readable keys."""
    from motet.core.config import get_config
    from motet.core.security.identity_provider_tokens import KeysUnavailable, fetch_keys
    from motet.core.surfaces import SurfaceRegistry
    from motet.core.tenancy.tenant_catalog_record import get_tenant_catalog_record

    own_issuer = str(get_config().jwt_issuer or "").strip()
    if own_issuer and provider.issuer.rstrip("/") == own_issuer.rstrip("/"):
        raise IdentityProviderInvalid("issuer is this Motet's own sign-in; its people are members already")
    project = get_tenant_catalog_record().get_project(provider.tenant_id, provider.project_id)
    if not project or (project.get("status") or "active") != "active":
        raise IdentityProviderInvalid(f"project_id: {provider.project_id!r} is not an active project")
    registry = SurfaceRegistry(provider.tenant_id)
    unknown = [surface for surface in provider.surfaces if not registry.exists(surface)]
    if unknown:
        raise IdentityProviderInvalid(f"surfaces: no surface {', '.join(repr(s) for s in unknown)} in the catalog")
    if provider.jwks_url:
        try:
            fetch_keys(provider.jwks_url)
        except KeysUnavailable as exc:
            raise IdentityProviderInvalid(f"jwks_url: {exc}") from exc


def _forget(tenant_id: str) -> None:
    """After a change: drop this process's cached reads and project the provider's spend limits."""
    from motet.core.security.identity_provider_tokens import provider_keys

    forget_providers(tenant_id)
    provider_keys.forget()
    try:
        from motet.core.cost.budget_record import get_budget_record, project_budget
        from motet.core.distributed.redis_manager import get_sync_redis_client

        project_budget(get_sync_redis_client("identity_providers"), get_budget_record(), tenant_id)
    except Exception as exc:
        # The platform's reconcile projects it within its pass.
        logger.error("identity_provider_limits_project_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)


def _stored(tenant_id: str, provider_id: str) -> IdentityProvider:
    tenant = normalize_tenant_id(tenant_id)
    found = next((p for p in get_identity_provider_record().providers(tenant) if p.provider_id == provider_id), None)
    if found is None:
        raise IdentityProviderNotFound(provider_id)
    return found


def create_provider(tenant_id: str, fields: Mapping[str, Any], *, actor: str) -> IdentityProvider:
    """Add a provider (Audit row first); ``IdentityProviderInvalid`` or ``IdentityProviderConflict`` when refused."""
    provider = provider_from_fields(tenant_id, _with_discovered_keys(fields))
    _check_against_the_organization(provider)
    _audit(CREATED, provider, actor)
    created = get_identity_provider_record().create(provider, actor=actor)
    _forget(provider.tenant_id)
    logger.info("identity_provider_created", tenant_id=provider.tenant_id, provider_id=provider.provider_id,
                issuer=provider.issuer, principal_id=actor)
    return created


def change_provider(tenant_id: str, provider_id: str, changes: Mapping[str, Any], *, actor: str) -> IdentityProvider:
    """Change a provider's fields, or disable or enable it (``disabled``); the Audit row names what changed."""
    stored = _stored(tenant_id, provider_id)
    unknown = sorted(set(changes) - CHANGEABLE - {"disabled"})
    if unknown:
        raise IdentityProviderInvalid(f"{', '.join(unknown)} cannot be changed")
    fields = {name: value for name, value in changes.items() if name in CHANGEABLE}
    changed = stored
    if fields:
        merged = stored.to_dict()
        merged.update(fields)
        # Naming one way to find keys replaces the other.
        if fields.get("jwks_url") and "public_keys" not in fields:
            merged["public_keys"] = []
        if fields.get("public_keys") and "jwks_url" not in fields:
            merged["jwks_url"] = ""
        changed = with_stamps(provider_from_fields(stored.tenant_id, merged), stored)
        _check_against_the_organization(changed)
    disabled = changes.get("disabled")
    names = sorted(fields) + ([("disabled" if disabled else "enabled")] if disabled is not None else [])
    if not names:
        return stored
    _audit(CHANGED, changed, actor, detail=f"changed {', '.join(names)}")
    record = get_identity_provider_record()
    result = record.update(changed) if fields else stored
    if result is not None and disabled is not None:
        result = record.set_disabled(stored.tenant_id, provider_id, bool(disabled))
    _forget(stored.tenant_id)
    if result is None:
        raise IdentityProviderNotFound(provider_id)
    logger.info("identity_provider_changed", tenant_id=stored.tenant_id, provider_id=provider_id,
                changed=names, principal_id=actor)
    return result


def delete_provider(tenant_id: str, provider_id: str, *, actor: str) -> None:
    """Delete a disabled provider (Audit row first); an enabled one is refused."""
    stored = _stored(tenant_id, provider_id)
    if stored.enabled:
        raise IdentityProviderInvalid("disable the provider before deleting it")
    _audit(DELETED, stored, actor)
    get_identity_provider_record().delete(stored.tenant_id, provider_id)
    _forget(stored.tenant_id)
    logger.info("identity_provider_deleted", tenant_id=stored.tenant_id, provider_id=provider_id,
                principal_id=actor)


__all__ = [
    "CHANGEABLE", "CHANGED", "CREATED", "DELETED", "IdentityProviderNotFound", "change_provider",
    "create_provider", "delete_provider",
]
