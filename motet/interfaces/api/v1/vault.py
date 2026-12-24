"""
Motet - Vault API

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Vault API for the Motet distributed framework.
    Provides REST API endpoints for secure storage and retrieval of sensitive data.
    Includes POST /resolve, through which a seat (vault lease) reads its
    own tenant's vault over HTTPS, POST /store and POST /delete,
    through which a seat writes it, and POST /oauth-refresh, through which
    a worker seat has a user's OAuth token refreshed.

Dependencies:
    - fastapi: Web framework for REST API
    - pydantic: Data validation and serialization
    - structlog: Structured logging
    - datetime: Time and date handling
    - motet.interfaces.api.shared.auth: Shared authentication utilities
    - motet.core.audit.events: the Audit row of each read, store and delete through ``/credentials``

Usage:
    from motet.interfaces.api.v1.vault import router
    
    # Include in FastAPI app
    app.include_router(router)

Notes:
    - Provides secure storage for sensitive data
    - Includes encryption and access control
    - Supports CRUD operations for vault items
    - Integrates with distributed architecture
    - ``/resolve`` refuses platform-private credentials (``platform:…``, such as
      the user grant signing key) to every seat lease
    - ``/resolve`` answers with a ``Server-Timing`` header (``auth``, ``find``,
      ``record`` when the row was read from Postgres, ``decrypt``,
      ``tracking``, ``total``; milliseconds) and logs the same on
      ``vault_resolve_success``, so a caller can split its round trip into
      the API's time and the path's
    - ``/store`` and ``/delete`` write inside the caller's tenant only, as
      ``/resolve`` reads: a lease acts for one of its tenant's principals
      with the running command's user grant; tenant keys, platform-private
      and platform-shared credentials (written to the platform's rows) are
      refused, and so are the ``global`` and ``motet`` scopes
    - ``POST /entry-use`` gives a tools bundle's code the value of a
      person's lockbox entry: a bundle seat's lease only, the bundle taken
      from the lease, the installed version naming the entry and declaring
      its hosts (``lockbox_bundles.asking_bundle``), the running command's
      user grant holding for the person and the bundle in every grant mode,
      and the person's use record; ``needs_consent`` and no value until the
      person allows the bundle. A bundle that holds no value (a skills
      bundle, whose scripts never do) is refused. ``/entry-state`` answers
      a bundle seat for its own bundle whatever consumer it names
    - ``POST`` / ``DELETE /credentials`` and ``POST /credentials/retrieve``
      (JWT) are a tenant admin's only (``require_tenant_admin``), and each
      writes its Audit row first (``api.vault_credential_stored``,
      ``_deleted``, ``_read``; never the value); when the row cannot be
      written nothing is done (503). ``GET /credentials`` gives any other
      member of the tenant the names of the shared credentials their scope
      reaches, nothing more
    - ``POST`` / ``DELETE /credentials`` (JWT) write in the caller's
      tenant. Platform credentials (platform-shared and ``platform:`` ids)
      are written and deleted only by a platform admin (``motet-admin`` in
      ``operator``), as the platform (no tenant); tenant KEKs (``encryption:tenant:…``) are
      refused to every JWT caller
    - ``POST /credentials/retrieve`` (JWT) reads in the caller's tenant
      under the same rule: platform credentials only for a platform admin,
      tenant KEKs never
    - ``POST /mcp/environment`` (JWT) describes an MCP server's environment
      for the caller and returns no value: each variable's name, ``set`` or
      ``missing`` with the reason, and which credential fills it (the
      caller's own lockbox entry with its scope, last four and account; the
      organization's; the platform's). It reads a person's entry through the
      lockbox's describe-only paths and other rows by their metadata, so it
      records no use. A variable only a platform credential fills is listed
      for a platform admin alone
    - ``GET /credentials`` leaves out tenant KEKs, provider keys and webhook
      signing secrets for every caller, and platform credentials for all but
      a platform admin. ``GET /stats`` counts the same rows for one tenant
      (a tenant admin's own); a platform admin naming no tenant counts every
      tenant's rows
    - A tenant's provider keys (``provider:{p}``) are refused on every JWT
      route and left out of the listing (they are set through
      ``/api/v1/providers``); ``/store`` and ``/delete`` refuse them;
      ``/resolve`` serves a worker seat its own tenant's and refuses them
      to a bundle seat
    - The platform's own provider keys (``{provider}_api_key``) are served
      over ``/resolve`` only when the caller's tenant's provider policy
      (read from the record) allows the platform's key for that provider
      and a ``refuse`` allowance is not used up (403 otherwise); a worker
      seat whose key has no vault row gets this process's configured key
    - A bundle's credential space (``bundle:…``) is refused on the JWT
      store, retrieve and delete: its secrets are set on the bundle
      (``/api/v1/bundles/{bundle}/secrets``). ``GET /credentials`` lists its
      rows read-only in ``bundle_spaces``, grouped by bundle. On
      ``/resolve`` a bundle seat reads only its own bundle's space; on
      ``/store`` and ``/delete`` a bundle seat writes only its own bundle's
      space, and no other seat writes a bundle's space
    - A tenant's webhook signing secrets (``webhook:{source}``) are refused
      on every JWT route, left out of the listing, and refused to every
      seat on ``/resolve``, ``/store`` and ``/delete``: only the
      webhooks API writes them and only its receiver reads them
    - ``POST /record`` (``record_router``) is the vault record
      (``vault.credentials``) for a process that holds the vault master key
      but no database URL (Compose workers, the scheduler): rows as ciphertext, the request signed with a key derived
      from the master key (``X-Motet-Vault-Record``). Only the internal app
      on ``MOTET_VAULT_RECORD_PORT`` serves it, never the public one. It
      takes no JWT or lease, and answers 503 on an API without
      the vault database URL
    - A row that is stored but does not decrypt answers 500
      ``record_unreadable`` on retrieve and ``/resolve``, never "not found"
      (``found: false``); a read that cannot reach Valkey or the record
      answers 503 ``unavailable`` (retryable), never ``found: false``
    - ``/resolve`` refuses a remote MCP server's sign-in record
      (``mcp_server:{server}:client``, its OAuth client) to every seat,
      and its key to every seat but a worker seat (the worker that starts
      the server's seat reads it and sends it in the link's ``spawn``)
    - ``/oauth-refresh`` takes only a worker seat's lease, acting for
      one of its tenant's principals under the running command's user
      grant (checked as ``/resolve`` checks it, for that principal's token
      row). The API refreshes the token when it is due and stores it; the
      answer carries no token, which the worker then reads with
      ``/resolve``. A seat reaches no token endpoint and holds no
      remote server's client
    - A person's lockbox token entry (``lockbox:entry:…``) is refused on
      every JWT route and left out of the listing: it is made and removed
      through the lockbox, and its value is never returned, to its owner
      included. ``/resolve`` serves it only to a worker seat of the
      tenant, only on behalf of the person it belongs to, under the running
      command's user grant, as it serves an OAuth token row; ``/store`` and
      ``/delete`` refuse it to every seat
    - An organization's own sign-in's client secret
      (``lockbox:org:{entry}:{tenant}:_client``) is refused by ``/resolve``
      to every seat, and on every JWT route as any ``lockbox:org:`` row is:
      only the API's OAuth manager reads it
    - An organization's own lockbox entry (``lockbox:org:…``) is refused on
      every JWT route, left out of the listing, and refused by ``/store`` and
      ``/delete`` to every seat: its admin makes and removes it through
      ``/api/v1/lockbox/organization``. ``/resolve`` serves it to a worker
      seat of the tenant only, for the project the key is (or, for the row
      that serves every project, the request's), and only when the
      lockbox's own checks hold there (``OrganizationLockbox.consent_refusal``):
      as the organization (no principal, or ``_org``), under a grant that
      verifies for the tenant, while a server acting as the organization is
      switched on there; or on behalf of a service principal under its
      grant, whose ``runas`` must name the bundle the share holds for, while
      a caller server is switched on there. ``/entry-state`` passes the
      verified ``runas`` to the lockbox: work is a service principal's only
      when its grant says so
    - ``/resolve`` refuses a person's sign-in row (``oauth:tokens:…``) to a
      bundle seat's lease, before the grant check, whatever grant the
      request carries: a bundle seat runs an author's code, and the lockbox
      is a sign-in's one reader for a server the person allowed. A bundle
      seat's ``/store`` and ``/delete`` take only its own bundle's space,
      so it neither writes nor deletes one. A worker seat is served a
      sign-in under the person's grant
    - ``/entry-check`` takes only a worker seat's lease, acting for
      one of its tenant's people under the running command's user grant.
      The API runs the entry's template check (the seat reaches no
      provider and writes no entry), records the result and answers how it
      ended with no token and no account name. It runs one check of an
      entry in five minutes (``lockbox.CHECK_FLOOR_SECONDS``) and answers
      ``not_checked`` in between
    - ``/entry-state`` takes any seat's lease, acting for one of its
      tenant's people under the running command's user grant, and answers
      whether a consumer (an MCP server, the agent's own code in a
      workspace, or a skills bundle) could use that person's lockbox
      entry now: the state, the entry's kind and scope, why it needs
      reconnecting, the level a workspace's or a skills bundle's use is
      at, and the entry's revision (a random id written with its
      secret, which the worker sends with the call so the server's seat
      runs it only from that entry). It carries no value,
      account name or last four, so a worker seat decides whether to
      prompt without receiving a token
    - The four seat lockbox routes below share one guard
      (``_seat_entry_request``): the lease's tenant, the seat role the
      route allows, the principal, and the running command's user grant.
      Each route's rules are an ``_EntryGuard``.
    - ``/entry-reach`` takes what ``/entry-describe`` does and answers where
      a person's app sign-in reaches (the accounts the app is installed on,
      asked of the provider) and the app's install link, for the note an
      agent reads beside that service's tool results.
    - ``/entry-describe`` and ``/entry-remove`` take only a worker seat's
      lease, acting for one of its tenant's people under the running
      command's user grant: what the agent's own lockbox tools ask.
      ``/entry-describe`` answers what the person's own Lockbox view shows
      for the entry their project uses (state, kind, scope, the account it
      acts as, a token's stored last four, what uses it), never a value
      and nothing computed from one. ``/entry-remove`` removes the entry
      that project uses, as ``DELETE /api/v1/lockbox/entries/{entry}``
      does for the person themself. No seat saves a token
    - ``POST /credentials/retrieve`` refuses a person's sign-in row
      (``oauth:tokens:…``), as it refuses a lockbox token entry: the
      lockbox API describes both and returns neither
"""

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Dict, Any, Optional, List, Tuple
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Depends, Request, Response, status
from pydantic import BaseModel, Field
import structlog

from ....core.distributed.seats.roles import BUNDLE_SEAT_ROLE, WORKER_ROLE
from ....core.security import lockbox_uses
from ....core.security.vault_service import (
    DistributedVaultService,
    CredentialType,
    CredentialScope,
)
from ....core.security.vault_client import get_vault_client
from ....core.security.record_errors import RecordUnreadable, VaultUnavailable
from ....core.security.tenant_key_versions import kek_tenant
from ....core.security.vault_record import PLATFORM_HOME
from ..shared.auth import (
    get_current_principal,
    is_platform_admin,
    is_tenant_admin,
    lease_bundle_id,
    require_tenant_access,
    require_tenant_admin,
)
from ..shared.identity import get_principal_context
from ....core.distributed.tenant_keys import TENANT_KEK_CREDENTIAL_PREFIX
from ....core.types import Principal

logger = structlog.get_logger(__name__)

# Create router for vault endpoints
router = APIRouter(prefix="/api/v1/vault", tags=["vault"])


# Pydantic models for API requests/responses
class StoreCredentialRequest(BaseModel):
    """Request model for storing a credential."""
    credential_id: str = Field(..., description="Unique identifier for the credential")
    credential_data: Dict[str, Any] = Field(..., description="The credential data to store")
    credential_type: CredentialType = Field(..., description="Type of credential")
    scope: CredentialScope = Field(..., description="Access scope for the credential")
    tenant_id: Optional[str] = Field(None, description="Tenant ID for tenant-scoped credentials")
    project_id: Optional[str] = Field(None, description="Project ID for project-scoped credentials")
    expires_at: Optional[datetime] = Field(None, description="Optional expiration time")
    tags: Optional[List[str]] = Field(None, description="Optional tags for categorization")
    description: str = Field("", description="Optional description")


class RetrieveCredentialRequest(BaseModel):
    """Request model for retrieving a credential."""
    credential_key: str = Field(..., description="Key identifying the credential to retrieve")
    tenant_id: Optional[str] = Field(None, description="Tenant ID for tenant-scoped credentials")
    project_id: Optional[str] = Field(None, description="Project ID for project-scoped credentials")


class CredentialResponse(BaseModel):
    """Response model for credential operations."""
    success: bool = Field(..., description="Whether the operation was successful")
    credential_data: Optional[Dict[str, Any]] = Field(default=None, description="The credential data")
    error_message: Optional[str] = Field(default=None, description="Error message if operation failed")
    access_granted_at: Optional[datetime] = Field(default=None, description="When access was granted")
    expires_at: Optional[datetime] = Field(default=None, description="When the credential expires")


class DeleteCredentialRequest(BaseModel):
    """Request model for deleting a credential."""
    credential_id: str = Field(..., description="ID of the credential to delete")


class MCPEnvironmentRequest(BaseModel):
    """Which MCP server's environment to describe, for the caller in the request's project."""
    mcp_server_id: str = Field(..., description="ID of the MCP server", json_schema_extra={"example": "github"})
    tenant_id: Optional[str] = Field(None, description="The organization to ask in; only a platform admin names "
                                     "one other than their own", json_schema_extra={"example": "acme"})


class MCPVariableCredential(BaseModel):
    """Which credential fills a variable, or would. Facts kept beside the credential; never a value or part of one."""
    whose: str = Field(..., description="person (the caller's own lockbox entry or stored credential), organization "
                       "(set by the organization) or platform", json_schema_extra={"example": "person"})
    kind: str = Field(..., description="token or sign_in (a person's lockbox entry), key, or oauth_client",
                      json_schema_extra={"example": "token"})
    entry: Optional[str] = Field(default=None, description="The person's lockbox entry, for a variable one fills",
                                 json_schema_extra={"example": "github"})
    scope: Optional[str] = Field(default=None, description="For a person's entry: organization (it serves every "
                                 "project) or project (this project's own)",
                                 json_schema_extra={"example": "organization"})
    last4: Optional[str] = Field(default=None, description="The last four characters the lockbox keeps for the "
                                 "person's own token entry; never given for a sign-in, an organization's key or a "
                                 "platform credential", json_schema_extra={"example": "4f2a"})
    account: Optional[str] = Field(default=None, description="The account the person's own entry acts as, where one "
                                   "is recorded", json_schema_extra={"example": "ada-lovelace"})


class MCPVariableStatus(BaseModel):
    """One environment variable of an MCP server: its name and whether it is set. It has no field for the value."""
    name: str = Field(..., description="The variable's name", json_schema_extra={"example": "GITHUB_PERSONAL_ACCESS_TOKEN"})
    status: str = Field(..., description="set or missing", json_schema_extra={"example": "set"})
    reason: Optional[str] = Field(default=None, description="Why a missing variable is missing: not_connected (the "
                                  "person has no entry), not_allowed (the person has not allowed this server to use "
                                  "it), needs_reconnect, not_set_up (the organization, or the platform, has stored "
                                  "none) or not_a_person (the caller is not a signed-in person)",
                                  json_schema_extra={"example": None})
    credential: MCPVariableCredential = Field(..., description="The credential that fills the variable, or would")


class MCPEnvironmentResponse(BaseModel):
    """The variables an MCP server's credentials fill for the caller, each set or missing. No value is returned."""
    mcp_server_id: str = Field(..., description="ID of the MCP server", json_schema_extra={"example": "github"})
    variables: List[MCPVariableStatus] = Field(default_factory=list, description="Each variable's name, whether it "
                                               "is set, and which credential fills it")
    success: bool = Field(..., description="Whether the server's environment could be described",
                          json_schema_extra={"example": True})
    error_message: Optional[str] = Field(default=None, description="Why not, when success is false",
                                         json_schema_extra={"example": None})


class VaultHealthResponse(BaseModel):
    """Response model for vault health check."""
    status: str = Field(..., description="Health status ('healthy' or 'unhealthy')")
    redis_connected: bool = Field(..., description="Whether Redis is reachable")
    timestamp: str = Field(..., description="ISO 8601 timestamp of the health check")
    error: Optional[str] = Field(default=None, description="Error message if unhealthy")


class VaultStatsData(BaseModel):
    """Vault statistics data."""
    total_credentials: int = Field(..., description="Live credentials in the vault's record: every tenant's, or the rows the credential listing shows for the tenant counted")
    active_credentials: int = Field(..., description="Credentials not past their expiry (the record serves only these)")
    expired_credentials: int = Field(..., description="Credentials past their expiry; the record serves none, so 0")
    vault_status: str = Field(..., description="'healthy' when the vault's record answered the count, else 'error'")


class VaultStatsResponse(BaseModel):
    """Response model for vault statistics."""
    status: str = Field(..., description="Operation status ('success' or 'error')")
    stats: VaultStatsData = Field(..., description="Vault statistics")
    error: Optional[str] = Field(default=None, description="Error message if the operation failed")


class MCPServersResponse(BaseModel):
    """Response model for supported MCP servers."""
    supported_mcp_servers: List[Dict[str, Any]] = Field(..., description="List of MCP server credential mappings")
    total_count: int = Field(..., description="Number of supported MCP servers")


class VaultResolveRequest(BaseModel):
    """Request for a seat's vault credential resolution."""
    credential_key: str = Field(..., description="Key identifying the credential to resolve")
    project_id: Optional[str] = Field(None, description="Project ID for scoped credentials")
    principal_id: Optional[str] = Field(
        None,
        description=(
            "Resolve on behalf of this principal, only ever inside the lease's tenant: a seat runs its "
            "tenant's users' commands and MCP children."
        ),
    )
    consumer: Optional[str] = Field(
        None,
        description=(
            "The MCP server the read is for (mcp:{server}). A service principal's read of the organization's "
            "entry is served only for an installed server that acts as each caller and whose use an admin "
            "switched on in the project"
        ),
        json_schema_extra={"example": "mcp:github"},
    )


class VaultResolveResponse(BaseModel):
    """Response for vault resolve: minimal payload for seats."""
    ok: bool = Field(..., description="Whether the credential was resolved successfully")
    found: bool = Field(False, description="Whether the credential exists")
    credential_data: Optional[Dict[str, Any]] = Field(None, description="The resolved credential data")
    error_code: Optional[str] = Field(None, description="Error code if resolution failed")
    error_message: Optional[str] = Field(None, description="Error message if resolution failed")


class VaultStoreRequest(BaseModel):
    """A credential a seat stores in its own tenant's vault."""
    credential_key: str = Field(..., description="Key of the credential to store",
                                json_schema_extra={"example": "github_api_key"})
    credential_data: Dict[str, Any] = Field(..., description="The credential's fields",
                                            json_schema_extra={"example": {"api_key": "<secret>"}})
    credential_type: CredentialType = Field(CredentialType.CUSTOM, description="Type of credential",
                                            json_schema_extra={"example": "custom"})
    scope: CredentialScope = Field(
        CredentialScope.PRINCIPAL,
        description="Who may read it: principal (the default) or tenant; global and motet are refused",
        json_schema_extra={"example": "principal"},
    )
    principal_id: Optional[str] = Field(
        None,
        description=(
            "Store on behalf of this principal, inside the lease's tenant, with the running command's user "
            "grant in the grant header when grants are on."
        ),
        json_schema_extra={"example": "acme-user"},
    )


class VaultDeleteRequest(BaseModel):
    """A credential a seat deletes from its own tenant's vault."""
    credential_key: str = Field(..., description="Key of the credential to delete",
                                json_schema_extra={"example": "github_api_key"})
    principal_id: Optional[str] = Field(
        None,
        description="Delete on behalf of this principal; the same rule as for a store",
        json_schema_extra={"example": "acme-user"},
    )


class VaultWriteResponse(BaseModel):
    """Whether a store or delete from a seat took effect."""
    ok: bool = Field(..., description="True when the credential was stored (or deleted)",
                     json_schema_extra={"example": True})
    error_message: Optional[str] = Field(None, description="Why not, when ok is false",
                                         json_schema_extra={"example": None})


def _resolve_as(own_principal_id: str, requested: Optional[str], credential_key: str = "") -> str:
    """The principal a seat's resolve or write runs as.

    A seat lease may name one of its tenant's principals: the tenant is
    fixed by the lease, never by the request, and a tenant's rows are only
    looked up inside it. The platform-shared credentials
    (``PLATFORM_VAULT_CREDENTIAL_IDS``) are the exception: they are read
    from the platform's rows whatever the tenant, so naming a platform
    principal there would hand a tenant seat the platform's keys. A lease
    never resolves one of those as someone else.
    """
    wanted = (requested or "").strip()
    if not wanted or wanted == own_principal_id:
        return own_principal_id
    from ....core.distributed.tenant_keys import PLATFORM_VAULT_CREDENTIAL_IDS

    if (credential_key or "").strip() in PLATFORM_VAULT_CREDENTIAL_IDS:
        raise HTTPException(status_code=403, detail="A seat cannot resolve a platform credential on behalf of another principal")
    return wanted


async def _get_seat_lease_principal(request: Request) -> Principal:
    """The seat whose vault lease authenticates ``/resolve``, ``/store`` and ``/delete``; 401 without one."""
    from ..shared.auth import get_seat_lease_principal

    started = time.perf_counter()
    try:
        return await get_seat_lease_principal(request)
    finally:
        request.state.vault_auth_ms = (time.perf_counter() - started) * 1000


# Vault service instance
_vault_service: Optional[DistributedVaultService] = None


def get_vault_service() -> DistributedVaultService:
    """Get the vault service instance."""
    global _vault_service
    
    if _vault_service is None:
        _vault_service = DistributedVaultService()
    
    return _vault_service


def _jwt_credential_tenant(principal: Principal, credential_id: str, tenant_id: Optional[str], *,
                           read: bool = False) -> Optional[str]:
    """The tenant a JWT read, store or delete of ``credential_id`` runs as; HTTPException when the caller may not.

    Tenant KEKs are refused to every JWT caller. Platform-only credentials
    (the platform-shared ids every tenant reads, and ``platform:…``) are
    read, written and deleted only by a platform caller, as the platform
    itself: no tenant. Everything else stays in ``tenant_id``.
    """
    from ....core.distributed.tenant_keys import is_platform_only_credential, is_tenant_kek_credential

    key = (credential_id or "").strip()
    if is_tenant_kek_credential(key):
        logger.warning("vault_tenant_kek_jwt_refused", credential_id=key, read=read,
                       principal_id=principal.id, tenant_id=principal.tenant_id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Tenant encryption keys are managed by the platform")
    _refuse_provider_key(principal, key, read=read)
    if is_platform_only_credential(key):
        if not is_platform_admin(principal):
            logger.warning("vault_platform_credential_read_refused" if read else "vault_platform_credential_write_refused",
                           credential_id=key, principal_id=principal.id, tenant_id=principal.tenant_id)
            verb = "read" if read else "change"
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail=f"Only a platform admin can {verb} a platform credential")
        return None
    return tenant_id


def _refuse_provider_key(principal: Principal, credential_id: str, *, read: bool) -> None:
    """403 for a tenant's provider key (``provider:{p}``): set through ``/api/v1/providers``, read only by model inference.

    And for a webhook signing secret (``webhook:{source}``): set through
    ``/api/v1/webhooks`` and read only by the webhook receiver; and for a
    remote MCP server's key (``mcp_server:{server}:key``): set through
    ``/api/v1/mcp/tenant-servers`` and read only by the tenant's worker seats;
    and for a person's lockbox token entry (``lockbox:entry:…``): made and
    removed through the lockbox, its value returned to no one; and, on a
    read, for a person's sign-in row (``oauth:tokens:…``).
    """
    from ....core.distributed.tenant_keys import (
        is_device_broker_credential, is_mcp_server_credential, is_provider_credential, is_webhook_secret_credential,
    )

    from ....core.security.lockbox import is_lockbox_entry_credential, is_sign_in_credential
    from ....core.security.lockbox_org import is_organization_entry_credential

    if is_lockbox_entry_credential(credential_id) or is_organization_entry_credential(credential_id):
        logger.warning("vault_lockbox_entry_jwt_refused", read=read, principal_id=principal.id,
                       tenant_id=principal.tenant_id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="A lockbox entry is made and removed through the lockbox and is never returned")
    if read and is_sign_in_credential(credential_id):
        # A person's sign-in: /api/v1/lockbox describes it; its tokens are returned to no one.
        logger.warning("vault_sign_in_jwt_read_refused", principal_id=principal.id, tenant_id=principal.tenant_id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="A sign-in's tokens are never returned; /api/v1/lockbox/entries describes it")
    if is_mcp_server_credential(credential_id):
        logger.warning("vault_mcp_server_key_jwt_refused", credential_id=credential_id, read=read,
                       principal_id=principal.id, tenant_id=principal.tenant_id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="A remote MCP server's key is set through /api/v1/mcp/tenant-servers and is never returned")
    if is_device_broker_credential(credential_id):
        logger.warning("vault_device_broker_key_jwt_refused", credential_id=credential_id, read=read,
                       principal_id=principal.id, tenant_id=principal.tenant_id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="The device broker key is the platform's and its device broker seat's; it is never returned")
    if is_webhook_secret_credential(credential_id):
        logger.warning("vault_webhook_secret_jwt_refused", credential_id=credential_id, read=read,
                       principal_id=principal.id, tenant_id=principal.tenant_id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Webhook signing secrets are set and rotated through /api/v1/webhooks and are never returned")

    if is_provider_credential(credential_id):
        logger.warning("vault_provider_key_jwt_refused", credential_id=credential_id, read=read,
                       principal_id=principal.id, tenant_id=principal.tenant_id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Provider keys are set and tested through /api/v1/providers and are never returned")


def _refuse_bundle_space_jwt(principal: Principal, credential_id: str, *, read: bool = False) -> None:
    """A bundle's space (``bundle:…``) is not reached through the generic vault API: 403.

    Its secrets are set on the bundle (``/api/v1/bundles/{bundle}/secrets``);
    its other rows are the bundle's own and are listed read-only here.
    """
    from motet_sdk.bundle_credentials import bundle_of_credential, is_bundle_credential

    if not is_bundle_credential(credential_id):
        return
    logger.warning("vault_bundle_space_jwt_refused", credential_id=(credential_id or "").strip(), read=read,
                   principal_id=principal.id, tenant_id=principal.tenant_id)
    bundle = bundle_of_credential(credential_id) or "{bundle}"
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(f"A bundle's credentials are not read or changed through the vault API: set its secrets with "
                f"/api/v1/bundles/{bundle}/secrets, and remove a row with /api/v1/bundles/{bundle}/credentials"),
    )


def _bundle_space_seat_refusal(principal: Principal, credential_key: str, *, write: bool) -> Optional[str]:
    """Why a seat may not reach ``credential_key`` in a bundle's space, else None.

    A bundle seat reads and writes only its own bundle's space
    (``bundle:{its bundle}:…``), and writes nothing else: bundle code never
    writes a shared row. Any other seat of the bundle's tenant reads its
    space and writes none.
    """
    from motet_sdk.bundle_credentials import bundle_of_credential, is_bundle_credential

    in_space = is_bundle_credential(credential_key)
    if not in_space and not write:
        return None
    own_bundle = lease_bundle_id(principal)
    if not in_space:
        return "A bundle seat writes only its own bundle's credentials" if own_bundle is not None else None
    target = bundle_of_credential(credential_key)
    if own_bundle is None:
        return "Only the bundle's own seat writes a bundle's credentials" if write else None
    if target != own_bundle:
        return "A bundle seat reaches only its own bundle's credentials"
    return None


def _enforce_bundle_space_seat(principal: Principal, credential_key: str, *, write: bool) -> None:
    refusal = _bundle_space_seat_refusal(principal, credential_key, write=write)
    if refusal:
        logger.warning("vault_bundle_space_seat_refused", credential_key=credential_key, write=write,
                       principal_id=principal.id, tenant_id=principal.tenant_id,
                       bundle_id=lease_bundle_id(principal))
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=refusal)


_JWT_WRITE_RESPONSES = {
    200: {"description": "Write answered (check 'success')"},
    401: {"description": "Missing or invalid token"},
    403: {"description": "Not the tenant's admin; or the credential is a tenant encryption key, or a platform "
                         "credential and the caller is not a platform admin"},
    503: {"description": "The write's Audit row could not be written; nothing changed"},
}

CREDENTIAL_STORED = "api.vault_credential_stored"
CREDENTIAL_READ = "api.vault_credential_read"
CREDENTIAL_DELETED = "api.vault_credential_deleted"


async def _audit_credential(principal: Principal, tenant_id: Optional[str], command_type: str,
                            credential_id: str) -> None:
    """The Audit row of a read, store or delete through ``/credentials``, written strictly before it.

    The row names the credential and who acted, never a value. A platform
    credential (no tenant) is recorded in the caller's own organization.
    When the row cannot be written nothing is read or changed (503).
    """
    from ....core.audit.events import record_api_action

    home = tenant_id or principal.tenant_id
    try:
        await asyncio.to_thread(record_api_action, {
            "command_id": str(uuid.uuid4()), "command_type": command_type, "tenant_id": home,
            "principal_id": principal.id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "item_ref": f"vault:{credential_id}",
        }, strict=True)
    except Exception as exc:
        logger.error("vault_credential_action_not_recorded", tenant_id=home, credential_id=credential_id,
                     command_type=command_type, principal_id=principal.id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="The vault action could not be recorded, so nothing was done") from exc


@router.post("/credentials", response_model=CredentialResponse, responses=_JWT_WRITE_RESPONSES)
async def store_credential(
    request: StoreCredentialRequest,
    principal: Principal = Depends(get_current_principal)
):
    """
    Store a credential in the vault.

    Needs ``tenant-admin`` of the tenant stored in. Writes an Audit row
    (``api.vault_credential_stored``) first. Platform credentials (shared
    provider keys and ``platform:`` ids) are stored only by a platform
    admin, on the platform's rows; tenant encryption keys are refused.
    """
    project_id, tenant_id, principal_id = get_principal_context(principal)
    tenant_id = require_tenant_admin(principal, request.tenant_id or tenant_id)
    _refuse_bundle_space_jwt(principal, request.credential_id)
    tenant_id = _jwt_credential_tenant(principal, request.credential_id, tenant_id)
    project_id_eff = request.project_id or project_id
    await _audit_credential(principal, tenant_id, CREDENTIAL_STORED, request.credential_id)
    try:
        vault_service = get_vault_service()
        success = vault_service.store_credential(
            credential_id=request.credential_id,
            credential_data=request.credential_data,
            credential_type=request.credential_type,
            scope=request.scope,
            principal_id=principal_id,
            tenant_id=tenant_id,
            project_id=project_id_eff,
            expires_at=request.expires_at,
            tags=request.tags,
            description=request.description
        )
        
        if success:
            logger.info("Credential stored via API",
                       credential_id=request.credential_id,
                       principal_id=principal_id,
                       tenant_id=tenant_id)
            
            return CredentialResponse(
                success=True,
                access_granted_at=datetime.utcnow()
            )
        else:
            return CredentialResponse(
                success=False,
                error_message="Failed to store credential"
            )
    
    except Exception as e:
        logger.error("Error storing credential via API",
                    credential_id=request.credential_id,
                    principal_id=principal_id,
                    error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}"
        )


_JWT_READ_RESPONSES = {
    200: {"description": "Read answered (check 'success')"},
    401: {"description": "Missing or invalid token"},
    403: {"description": "Not the tenant's admin; or the credential is a tenant encryption key, or a platform "
                         "credential and the caller is not a platform admin"},
    503: {"description": "The read's Audit row could not be written, or the vault's store could not be read "
                         "(code unavailable); retry"},
}


@router.post("/credentials/retrieve", response_model=CredentialResponse, responses=_JWT_READ_RESPONSES)
async def retrieve_credential(
    request: RetrieveCredentialRequest,
    principal: Principal = Depends(get_current_principal)
):
    """
    Retrieve a credential from the vault.

    Needs ``tenant-admin`` of the tenant read from; reads subject to the
    credential's scope. Writes an Audit row (``api.vault_credential_read``)
    before the read. Platform credentials (shared provider keys and
    ``platform:`` ids) are read only by a platform admin, from the
    platform's rows; tenant encryption keys are refused.
    """
    project_id, tenant_id, principal_id = get_principal_context(principal)
    tenant_id = require_tenant_admin(principal, request.tenant_id or tenant_id)
    _refuse_bundle_space_jwt(principal, request.credential_key, read=True)
    tenant_id = _jwt_credential_tenant(principal, request.credential_key, tenant_id, read=True)
    project_id_eff = request.project_id or project_id
    await _audit_credential(principal, tenant_id, CREDENTIAL_READ, request.credential_key)
    try:
        vault_service = get_vault_service()
        from ....core.security.vault_service import CredentialAccessRequest
        access_request = CredentialAccessRequest(
            principal_id=principal_id,
            tenant_id=tenant_id,
            project_id=project_id_eff,
            credential_key=request.credential_key
        )
        response = vault_service.retrieve_credential(access_request)
        if response.success:
            logger.info("Credential retrieved via API",
                       credential_key=request.credential_key,
                       principal_id=principal_id,
                       tenant_id=tenant_id)
        
        return CredentialResponse(
            success=response.success,
            credential_data=response.credential_data,
            error_message=response.error_message,
            access_granted_at=response.access_granted_at,
            expires_at=response.expires_at
        )
    
    except (RecordUnreadable, VaultUnavailable):
        # The row is there and does not decrypt (500 record_unreadable), or the
        # vault is unreachable (503 unavailable): never "not found".
        raise
    except Exception as e:
        logger.error("Error retrieving credential via API",
                    credential_key=request.credential_key,
                    principal_id=principal_id,
                    error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}"
        )


def _bundle_space_groups(rows: List[Any]) -> List[Dict[str, Any]]:
    """Rows of bundle spaces (metadata) grouped by bundle, for the read-only listing: never a value."""
    from motet_sdk.bundle_credentials import parse_bundle_credential

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for cred in rows:
        ref = parse_bundle_credential(cred.credential_id)
        if ref is None:
            continue
        created = getattr(cred, "created_at", None)
        groups.setdefault(ref.bundle_id, []).append({
            "credential_id": cred.credential_id,
            "name": ref.name,
            "scope": ref.scope,
            "principal_id": ref.principal_id or None,
            "tenant_id": cred.tenant_id or "",
            "set_at": created.isoformat() if hasattr(created, "isoformat") else (str(created) if created else None),
            "set_by": getattr(cred, "created_by", "") or None,
        })
    return [{"bundle_id": bundle, "credentials": sorted(items, key=lambda r: r["credential_id"])}
            for bundle, items in sorted(groups.items())]


def _jwt_listed(credential_id: str, *, platform_admin: bool) -> bool:
    """Whether the JWT listing (and the stats that count it) shows ``credential_id``.

    Left out for every caller: tenant KEKs (managed by the platform, every
    JWT action on them is refused), provider keys (listed by
    ``/api/v1/providers``), webhook signing secrets (by
    ``/api/v1/webhooks``), remote MCP server keys (by
    ``/api/v1/mcp/tenant-servers``) and people's lockbox token entries
    (shown by the lockbox). Platform credentials only for a platform admin.
    """
    from ....core.distributed.tenant_keys import (
        is_device_broker_credential, is_mcp_server_credential, is_platform_only_credential, is_provider_credential,
        is_tenant_kek_credential, is_webhook_secret_credential,
    )

    from ....core.security.lockbox import is_lockbox_entry_credential
    from ....core.security.lockbox_org import is_organization_entry_credential

    return not (is_tenant_kek_credential(credential_id)
                or is_lockbox_entry_credential(credential_id)
                or is_organization_entry_credential(credential_id)
                or is_device_broker_credential(credential_id)
                or is_mcp_server_credential(credential_id)
                or is_provider_credential(credential_id)
                or is_webhook_secret_credential(credential_id)
                or (not platform_admin and is_platform_only_credential(credential_id)))


@router.get("/credentials")
async def list_credentials(
    tenant_id: Optional[str] = None,
    project_id: Optional[str] = None,
    credential_type: Optional[CredentialType] = None,
    principal: Principal = Depends(get_current_principal),
):
    """
    List credentials accessible to the current principal.

    A ``tenant-admin`` of the tenant listed (a platform admin names any
    tenant) gets every row's metadata. Any other member of the tenant gets
    the names (``credential_id`` only) of the shared credentials their own
    scope reaches, and no bundle spaces. Platform credentials appear only
    to a platform admin. Tenant encryption keys, provider keys and webhook
    signing secrets are never listed. The tenant's shared credentials are
    in ``credentials``; the rows of its bundles' credential spaces are
    listed read-only in ``bundle_spaces``, grouped by bundle (metadata
    only). A bundle's secrets are set on the bundle
    (``/api/v1/bundles/{bundle}/secrets``). No value is ever listed.
    """
    try:
        p_project_id, p_tenant_id, p_principal_id = get_principal_context(principal)
        eff_tenant_id = require_tenant_access(principal, tenant_id or p_tenant_id)
        admin = is_tenant_admin(principal, eff_tenant_id)
        eff_project_id = project_id or p_project_id
        vault_service = get_vault_service()
        credentials = vault_service.list_credentials(
            principal_id=p_principal_id,
            tenant_id=eff_tenant_id,
            project_id=eff_project_id,
            credential_type=credential_type,
            include_all=admin,
        )
        platform_admin = is_platform_admin(principal)
        credentials = [c for c in credentials if _jwt_listed(c.credential_id, platform_admin=platform_admin)]
        logger.info("Credentials listed via API",
                   principal_id=p_principal_id,
                   tenant_id=p_tenant_id,
                   admin=admin,
                   credential_count=len(credentials))
        from motet_sdk.bundle_credentials import is_bundle_credential

        bundle_rows = [cred for cred in credentials if is_bundle_credential(cred.credential_id)]
        credentials = [cred for cred in credentials if not is_bundle_credential(cred.credential_id)]
        if not admin:
            return {
                "status": "success",
                "bundle_spaces": [],
                "credentials": [{"credential_id": cred.credential_id} for cred in credentials],
                "total_count": len(credentials),
            }

        return {
            "status": "success",
            "bundle_spaces": _bundle_space_groups(bundle_rows),
            "credentials": [
                {
                    "credential_id": cred.credential_id,
                    "credential_type": cred.credential_type.value if hasattr(cred.credential_type, 'value') else str(cred.credential_type),
                    "scope": cred.scope.value if hasattr(cred.scope, 'value') else str(cred.scope),
                    "principal_id": cred.principal_id or "",
                    "tenant_id": cred.tenant_id or "",
                    "project_id": cred.project_id or "",
                    "description": cred.description or "",
                    "created_at": cred.created_at.isoformat() if hasattr(cred.created_at, 'isoformat') else str(cred.created_at),
                    "expires_at": cred.expires_at.isoformat() if cred.expires_at and hasattr(cred.expires_at, 'isoformat') else (str(cred.expires_at) if cred.expires_at else None),
                    "tags": cred.tags or []
                }
                for cred in credentials
            ],
            "total_count": len(credentials)
        }
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error listing credentials via API", error=str(e))
        
        return {
            "status": "error",
            "error": str(e),
            "credentials": [],
            "total_count": 0
        }


@router.get("/credentials/{credential_id}")
async def get_credential(
    credential_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """
    Get a single credential by ID.

    Requires authentication. A tenant admin sees any credential of its own
    tenant; a platform admin also sees the platform's. Other principals see
    only credentials in their own scope.
    """
    try:
        _, p_tenant_id, p_principal_id = get_principal_context(principal)
        vault_service = get_vault_service()
        credentials = vault_service.list_credentials(
            principal_id=p_principal_id,
            tenant_id=p_tenant_id,
            include_all=is_tenant_admin(principal, p_tenant_id),
        )
        if not is_platform_admin(principal):
            from ....core.distributed.tenant_keys import is_platform_only_credential

            credentials = [c for c in credentials if not is_platform_only_credential(c.credential_id)]
        
        # Find the credential by ID
        credential = next((c for c in credentials if c.credential_id == credential_id), None)
        
        if not credential:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Credential not found: {credential_id}"
            )
        
        return {
            "status": "success",
            "credential": {
                "credential_id": credential.credential_id,
                "credential_type": credential.credential_type.value if hasattr(credential.credential_type, 'value') else str(credential.credential_type),
                "scope": credential.scope.value if hasattr(credential.scope, 'value') else str(credential.scope),
                "principal_id": credential.principal_id or "",
                "tenant_id": credential.tenant_id or "",
                "project_id": credential.project_id or "",
                "description": credential.description or "",
                "created_at": credential.created_at.isoformat() if hasattr(credential.created_at, 'isoformat') else str(credential.created_at),
                "expires_at": credential.expires_at.isoformat() if credential.expires_at and hasattr(credential.expires_at, 'isoformat') else (str(credential.expires_at) if credential.expires_at else None),
                "tags": credential.tags or []
            }
        }
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting credential via API", 
                    credential_id=credential_id,
                    error=str(e))
        
        return {
            "status": "error",
            "error": str(e)
        }


@router.delete("/credentials", response_model=CredentialResponse, responses=_JWT_WRITE_RESPONSES)
async def delete_credential(
    request: DeleteCredentialRequest,
    principal: Principal = Depends(get_current_principal)
):
    """
    Delete a credential from the vault.

    Needs ``tenant-admin`` of the caller's tenant. Deletes from it a
    credential the caller owns or one with no owner, after writing an Audit
    row (``api.vault_credential_deleted``). Platform credentials are
    deleted only by a platform admin; tenant encryption keys are refused.
    """
    _, tenant_id, principal_id = get_principal_context(principal)
    tenant_id = require_tenant_admin(principal, tenant_id)
    _refuse_bundle_space_jwt(principal, request.credential_id)
    tenant_id = _jwt_credential_tenant(principal, request.credential_id, tenant_id)
    await _audit_credential(principal, tenant_id, CREDENTIAL_DELETED, request.credential_id)
    try:
        vault_service = get_vault_service()
        success = vault_service.delete_credential(
            credential_id=request.credential_id,
            principal_id=principal_id,
            tenant_id=tenant_id,
        )
        if success:
            logger.info("vault_credential_deleted", credential_id=request.credential_id,
                        principal_id=principal_id, tenant_id=tenant_id)
            return CredentialResponse(success=True)
        else:
            return CredentialResponse(
                success=False,
                error_message="Failed to delete credential or insufficient permissions"
            )
    
    except Exception as e:
        logger.error("Error deleting credential via API",
                    credential_id=request.credential_id,
                    principal_id=principal_id,
                    error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}"
        )


@router.post("/mcp/environment", response_model=MCPEnvironmentResponse)
async def get_mcp_environment_variables(
    request: MCPEnvironmentRequest,
    principal: Principal = Depends(get_current_principal)
):
    """
    Describe an MCP server's environment for the caller: each variable's name and whether it is set.

    For every variable the server's credentials fill, in the request's
    project: ``set`` or ``missing``, why a missing one is missing, and which
    credential fills it (the caller's own lockbox entry, with its scope, the
    last four characters the lockbox keeps for a token and the account it
    acts as; a key set by the organization; or the platform's). No value is
    returned to any caller. It is a description, not a use: nothing is
    recorded and no consent is asked. A variable only a platform credential
    fills is listed for a platform admin alone; tenant encryption keys and
    provider keys never are.
    """
    project_id, tenant_id, principal_id = get_principal_context(principal)
    tenant_id = require_tenant_access(principal, request.tenant_id, fallback=tenant_id)
    try:
        from ....core.security.vault_mcp_integration import get_vault_mcp_integration
        from motet.core.commands.base import CommandContext
        context = CommandContext(
            task_id="api_request",
            conversation_id="",
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id or "default",
        )
        described = await get_vault_mcp_integration().describe_environment(
            request.mcp_server_id, context, include_platform_credentials=is_platform_admin(principal))
        variables = [
            MCPVariableStatus(
                name=variable.name, status="set" if variable.is_set else "missing",
                reason=None if variable.is_set else variable.reason,
                credential=MCPVariableCredential(
                    whose=variable.whose, kind=variable.kind, entry=variable.entry or None,
                    scope=variable.scope or None, last4=variable.last4 or None, account=variable.account or None))
            for variable in described
        ]
        logger.info("mcp_environment_described",
                    mcp_server_id=request.mcp_server_id, principal_id=principal_id, tenant_id=tenant_id,
                    project_id=context.project_id, variables=len(variables),
                    missing=sum(1 for variable in variables if variable.status == "missing"))
        return MCPEnvironmentResponse(mcp_server_id=request.mcp_server_id, variables=variables, success=True)

    except Exception as e:
        logger.error("mcp_environment_describe_failed",
                     mcp_server_id=request.mcp_server_id, principal_id=principal_id, tenant_id=tenant_id,
                     error=str(e), error_type=type(e).__name__, exc_info=True)
        return MCPEnvironmentResponse(
            mcp_server_id=request.mcp_server_id,
            variables=[],
            success=False,
            error_message=str(e)
        )


@router.get("/mcp/servers", response_model=MCPServersResponse)
async def get_supported_mcp_servers(principal: Principal = Depends(get_current_principal)):
    """
    Get list of MCP servers with registered credential mappings.
    
    Requires authentication.
    """
    _, _, principal_id = get_principal_context(principal)
    try:
        from ....core.security.vault_mcp_integration import get_vault_mcp_integration
        integration = get_vault_mcp_integration()
        servers = integration.get_supported_mcp_servers()
        # API model expects structured entries; integration returns server id strings.
        return {
            "supported_mcp_servers": [{"server_id": sid} for sid in servers],
            "total_count": len(servers),
        }
    except Exception as e:
        logger.error("Error getting supported MCP servers via API",
                    principal_id=principal_id,
                    error=str(e))
        
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}"
        )


@router.get("/health", response_model=VaultHealthResponse)
async def vault_health_check():
    """
    Health check endpoint for the vault service.
    
    No authentication required.
    """
    try:
        get_vault_service()
        
        # Simple health check - try to connect to Redis
        from ....core.distributed.redis_manager import redis_health_check
        redis_healthy = await redis_health_check("vault_service")
        
        return {
            "status": "healthy" if redis_healthy else "unhealthy",
            "redis_connected": redis_healthy,
            "timestamp": datetime.utcnow().isoformat()
        }
    
    except Exception as e:
        logger.error("Vault health check failed", error=str(e))
        
        return {
            "status": "unhealthy",
            "redis_connected": False,
            "error": str(e),
            "timestamp": datetime.utcnow().isoformat()
        }


_STATS_RESPONSES = {
    200: {"description": "Stats answered (check 'status')"},
    401: {"description": "Missing or invalid token"},
    403: {"description": "The caller is not the admin of the tenant counted (its own when it names none)"},
}


@router.get("/stats", response_model=VaultStatsResponse, responses=_STATS_RESPONSES)
async def get_vault_stats(
    tenant_id: Optional[str] = None,
    principal: Principal = Depends(get_current_principal),
):
    """
    Get vault statistics for the ops dashboard: the live rows of the vault's record, counted there.

    A platform admin naming no tenant counts every tenant's rows. With a
    tenant (a tenant admin's is always its own) the count is the rows
    ``GET /credentials`` lists for that tenant: its shared credentials and
    its bundles' rows. The record answering the count is the health probe.
    """
    platform_admin = is_platform_admin(principal)
    eff_tenant_id: Optional[str] = None
    if tenant_id or not platform_admin:
        p_tenant_id = get_principal_context(principal)[1]
        eff_tenant_id = require_tenant_admin(principal, tenant_id or p_tenant_id)
    try:
        record = get_vault_service().record
        if eff_tenant_id is None:
            total_credentials = len(await asyncio.to_thread(record.list_ids))
        else:
            rows = await asyncio.to_thread(record.list_ids, [eff_tenant_id, PLATFORM_HOME])
            total_credentials = sum(1 for _, credential_id in rows
                                    if _jwt_listed(credential_id, platform_admin=platform_admin))
        return {
            "status": "success",
            "stats": {
                "total_credentials": total_credentials,
                "active_credentials": total_credentials,
                "expired_credentials": 0,
                "vault_status": "healthy",
            }
        }
    
    except Exception as e:
        logger.error("Error getting vault stats via API", error=str(e))
        
        return {
            "status": "error",
            "error": str(e),
            "stats": {
                "total_credentials": 0,
                "active_credentials": 0,
                "expired_credentials": 0,
                "vault_status": "error"
            }
        }


@router.get("/metrics")
async def get_vault_metrics(principal: Principal = Depends(get_current_principal)):
    """
    Get vault service metrics.
    
    Requires authentication.
    """
    _, _, principal_id = get_principal_context(principal)
    try:
        vault_client = get_vault_client()
        metrics = vault_client.get_metrics()
        return {
            "vault_client_metrics": metrics,
            "timestamp": datetime.utcnow().isoformat()
        }
    except Exception as e:
        logger.error("Error getting vault metrics via API",
                    principal_id=principal_id,
                    error=str(e))
        
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}"
        )


def _enforce_tenant_kek_scope(credential_key: str, tenant_id: Optional[str], *, bundle_seat: bool = False) -> None:
    """Block cross-tenant KEK access from seats.

    Tenant KEKs are stored with GLOBAL scope (so platform processes can
    access any tenant's key). A seat (vault lease) gets its own tenant's
    KEK and the shared ``discovery-tenant`` one, nothing else; a bundle seat gets only its own tenant's (it runs no
    MCP discovery). This guard runs before the vault service's own
    _check_authorization (which allows GLOBAL).
    """
    if not credential_key.startswith(TENANT_KEK_CREDENTIAL_PREFIX):
        return
    # A kept version (``encryption:tenant:{tid}:v{n}``) is the same tenant's key, under the same check.
    requested_tenant = kek_tenant(credential_key) or ""
    # The one shared tenant a seat may read: MCP discovery
    # instances run as ``discovery-tenant``. Everything the platform sends a
    # seat, and everything a seat sends the platform, is encrypted under the
    # seat's own tenant, so ``platform`` (and the ``default`` fallbacks) are
    # refused like any other tenant.
    from ....core.distributed.tenant_keys import SHARED_KEK_TENANTS

    if requested_tenant in SHARED_KEK_TENANTS and not bundle_seat:
        return
    if not tenant_id or requested_tenant != tenant_id:
        logger.warning(
            "vault_resolve_cross_tenant_kek_blocked",
            credential_key=credential_key,
            requested_tenant=requested_tenant,
            seat_tenant=tenant_id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Seat tenant '{tenant_id}' cannot access KEK for "
                f"tenant '{requested_tenant}'"
            ),
        )


@router.post(
    "/resolve",
    response_model=VaultResolveResponse,
    responses={
        200: {"description": "Credential resolved (check 'found' field)"},
        401: {"description": "Invalid or missing seat lease"},
        500: {"description": "Internal vault error, or the row is stored but does not decrypt (code record_unreadable)"},
        503: {"description": "The vault's store could not be read (code unavailable); retry"},
    },
)
async def resolve_credential(
    body: VaultResolveRequest,
    request: Request,
    response: Response,
    principal: Principal = Depends(_get_seat_lease_principal),
):
    """
    Resolve a vault credential for a seat.

    Seats call this endpoint over HTTPS, authenticated with their vault lease.
    The ``Server-Timing`` header says where the API spent the request's time.
    """
    started = time.perf_counter()
    _, tenant_id, own_principal_id = get_principal_context(principal)

    from ....core.distributed.tenant_keys import is_platform_private_credential

    if is_platform_private_credential(body.credential_key):
        # The user grant signing key and its kind: platform processes read
        # them in-process; a seat never gets them.
        raise HTTPException(status_code=403, detail="This credential is not resolvable by a seat")
    from ....core.distributed.tenant_keys import is_platform_tenant_id

    if is_platform_tenant_id(tenant_id):
        # ``platform`` is the control plane's namespace: no seat runs as it,
        # so a lease that says so is refused outright.
        logger.error("vault_resolve_platform_tenant_refused", credential_key=body.credential_key)
        raise HTTPException(status_code=403, detail="No seat resolves credentials as the platform tenant")
    _enforce_tenant_kek_scope(body.credential_key, tenant_id, bundle_seat=lease_bundle_id(principal) is not None)
    _enforce_bundle_space_seat(principal, body.credential_key, write=False)
    from ....core.distributed.tenant_keys import is_webhook_secret_credential

    if is_webhook_secret_credential(body.credential_key):
        # Only the API's webhook receiver reads them: a seat that could would forge deliveries.
        raise HTTPException(status_code=403, detail="A seat cannot resolve a webhook signing secret")
    claims = getattr(principal, "claims", None) or {}
    from ....core.distributed.seats.registry import DEVICE_BROKER_SEAT_ROLE
    from ....core.distributed.tenant_keys import is_device_broker_credential, is_mcp_server_credential

    if is_mcp_server_credential(body.credential_key) and body.credential_key.strip().endswith(":client"):
        # A remote server's sign-in record holds its OAuth client: only the API signs in and refreshes.
        logger.warning("vault_resolve_mcp_server_sign_in_refused", tenant_id=tenant_id,
                       seat_role=claims.get("seat_role"))
        raise HTTPException(status_code=403, detail="No seat resolves a remote MCP server's sign-in")
    if is_mcp_server_credential(body.credential_key) and not _reads_mcp_credentials(claims):
        # The worker that starts the server's seat hands it to that server's bridge; no bundle or
        # device seat holds it.
        logger.warning("vault_resolve_mcp_server_key_refused", tenant_id=tenant_id,
                       seat_role=claims.get("seat_role"))
        raise HTTPException(status_code=403, detail="Only a worker seat resolves a remote MCP server's key")

    from ....core.security.lockbox import is_lockbox_entry_credential
    from ....core.security.lockbox_org import is_organization_entry_credential

    from ....core.security.lockbox_org import is_sign_in_client_credential

    if is_sign_in_client_credential(body.credential_key):
        # An organization's own sign-in's client secret: only the API's OAuth manager sends it, to the sign-in's
        # token address. No seat holds it.
        logger.warning("vault_resolve_sign_in_client_refused", tenant_id=tenant_id, seat_role=claims.get("seat_role"))
        raise HTTPException(status_code=403, detail="No seat resolves an organization's sign-in client")
    organization_read = False
    if is_organization_entry_credential(body.credential_key):
        # The organization's own entry: the worker that starts a server acting as the organization reads it, or a
        # service principal's call reads it under that principal's grant. No other seat holds it.
        if not _reads_mcp_credentials(claims):
            logger.warning("vault_resolve_organization_entry_refused", tenant_id=tenant_id,
                           seat_role=claims.get("seat_role"))
            raise HTTPException(status_code=403, detail="Only a worker seat resolves an organization's lockbox entry")
        from ....core.security.lockbox_org import ORGANIZATION_PRINCIPAL

        from ....core.security.user_grant_check import check_tenant_grant, verified_run_as
        from ....core.security.user_grant_token import USER_GRANT_HEADER

        organization_read = (body.principal_id or "").strip() in ("", ORGANIZATION_PRINCIPAL)
        grant = request.headers.get(USER_GRANT_HEADER)
        if organization_read:
            # Inside a command only: the running command's grant must verify for the tenant and this lease.
            refused = check_tenant_grant(grant, tenant_id=tenant_id or "", lease_hash=claims.get("lease_hash"),
                                         credential_key=body.credential_key, seat_id=claims.get("seat_id"))
            if refused:
                raise HTTPException(status_code=403, detail=refused)
            run_as = ""
        else:
            run_as = verified_run_as(grant, tenant_id=tenant_id or "", principal_id=(body.principal_id or "").strip(),
                                     lease_hash=claims.get("lease_hash"))
        refused = _organization_read_refusal(tenant_id or "", body.credential_key, body.project_id,
                                             ORGANIZATION_PRINCIPAL if organization_read else
                                             (body.principal_id or "").strip(), run_as, consumer=body.consumer)
        if refused:
            logger.warning("vault_resolve_organization_entry_refused", tenant_id=tenant_id, reason=refused,
                           seat_role=claims.get("seat_role"))
            raise HTTPException(status_code=403, detail=refused)
    if is_lockbox_entry_credential(body.credential_key):
        # A person's token entry: a worker starts that person's instance with it; no other seat holds it,
        # and no seat reads it as itself. The grant check below is the one an OAuth token row gets.
        if not _reads_mcp_credentials(claims):
            logger.warning("vault_resolve_lockbox_entry_refused", tenant_id=tenant_id,
                           seat_role=claims.get("seat_role"))
            raise HTTPException(status_code=403, detail="Only a worker seat resolves a lockbox entry")
        if (body.principal_id or "").strip() in ("", own_principal_id):
            raise HTTPException(status_code=403, detail="A lockbox entry is resolved only for the person it belongs to")
    if is_device_broker_credential(body.credential_key) and claims.get("seat_role") != DEVICE_BROKER_SEAT_ROLE:
        # The key its devices trust: whoever reads it can stand in for the broker.
        logger.warning("vault_resolve_device_broker_key_refused", tenant_id=tenant_id,
                       seat_role=claims.get("seat_role"))
        raise HTTPException(status_code=403, detail="Only the tenant's device broker seat resolves its key")
    if claims.get("seat_role") == BUNDLE_SEAT_ROLE:
        from ....core.distributed.tenant_keys import PLATFORM_VAULT_CREDENTIAL_IDS, is_provider_credential

        if (body.credential_key or "").strip() in PLATFORM_VAULT_CREDENTIAL_IDS:
            # A bundle seat runs author-chosen packages: the platform's shared
            # keys (provider, GitHub, Google, Langfuse) never reach it.
            raise HTTPException(status_code=403, detail="A bundle seat cannot resolve a platform credential")
        if is_provider_credential(body.credential_key):
            # Nor the tenant's own provider keys: model calls go to the tenant's worker seats.
            raise HTTPException(status_code=403, detail="A bundle seat cannot resolve a provider key")
        from ....core.security.lockbox import is_sign_in_credential

        if is_sign_in_credential(body.credential_key):
            # Nor a person's sign-in, whatever grant the request carries and whatever the bundle's manifest
            # declares: the lockbox is its one reader, for an MCP server that person allowed.
            logger.warning("vault_resolve_sign_in_refused", tenant_id=tenant_id, seat_role=claims.get("seat_role"),
                           seat_id=claims.get("seat_id"), bundle_id=lease_bundle_id(principal))
            raise HTTPException(status_code=403, detail="A bundle seat cannot resolve a person's sign-in: "
                                                        "call an MCP server's tool to act as the person")
    platform_provider = _platform_provider_key(body.credential_key)
    if platform_provider:
        refusal = _platform_key_refusal(tenant_id, platform_provider)
        if refusal:
            logger.info("vault_resolve_platform_key_refused", provider=platform_provider, tenant_id=tenant_id,
                        reason=refusal)
            raise HTTPException(status_code=403, detail=refusal)
    from ....core.models.endpoint_store import OPERATOR_ROW

    if body.credential_key == OPERATOR_ROW:
        if not _is_worker_seat(claims):
            logger.warning("vault_resolve_operator_endpoints_refused", tenant_id=tenant_id,
                           seat_role=claims.get("seat_role"))
            raise HTTPException(status_code=403, detail="Only a worker seat resolves the operator's model endpoints")
        return VaultResolveResponse(ok=True, found=True, error_code=None, error_message=None,
                                    credential_data=_operator_endpoints_for(tenant_id))
    # The organization's own read names no person: it reads the tenant row as the seat itself.
    principal_id = own_principal_id if organization_read else _resolve_as(own_principal_id, body.principal_id,
                                                                           body.credential_key)
    if principal_id != own_principal_id:
        # On a user's behalf: the seat presents the running command's user grant.
        from ....core.security.user_grant_check import check_resolve_grant
        from ....core.security.user_grant_token import USER_GRANT_HEADER

        # A bundle seat's grant must be narrowed to its own bundle (and bound to its lease).
        bundle_id = lease_bundle_id(principal)
        refusal = check_resolve_grant(
            request.headers.get(USER_GRANT_HEADER), tenant_id=tenant_id or "", principal_id=principal_id,
            lease_hash=claims.get("lease_hash"), credential_key=body.credential_key, seat_id=claims.get("seat_id"),
            bundle_id=bundle_id,
        )
        if refusal:
            raise HTTPException(status_code=403, detail=refusal)
    # A KEK lives in the tenant it names. The guard above has just allowed
    # that tenant (the caller's own, or ``discovery-tenant``); looking it up
    # inside the caller's tenant would find nothing for the shared one.
    # Every other key stays inside the caller's tenant.
    lookup_tenant_id = kek_tenant(body.credential_key) or tenant_id

    try:
        vault_service = get_vault_service()
        from ....core.security.vault_service import CredentialAccessRequest

        access_request = CredentialAccessRequest(
            principal_id=principal_id,
            tenant_id=lookup_tenant_id,
            project_id=body.project_id,
            credential_key=body.credential_key,
        )
        retrieved = vault_service.retrieve_credential(access_request)
        timings = {"auth": getattr(request.state, "vault_auth_ms", 0.0), **retrieved.timings_ms,
                   "total": (time.perf_counter() - started) * 1000}
        response.headers["Server-Timing"] = ", ".join(f"{name};dur={ms:.1f}" for name, ms in timings.items())
        if retrieved.success:
            logger.info(
                "vault_resolve_success",
                credential_key=body.credential_key,
                principal_id=principal_id,
                duration_ms=round(timings["total"], 1),
                timings_ms={name: round(ms, 1) for name, ms in timings.items()},
                row_source=retrieved.row_source,
            )
            return VaultResolveResponse(
                ok=True,
                found=retrieved.credential_data is not None,
                credential_data=retrieved.credential_data,
                error_code=None,
                error_message=None,
            )
        if platform_provider and _is_worker_seat(claims):
            # The platform's key lives in this process's configuration rather than a vault row.
            from ....core.models.provider_keys import platform_key_value

            value = platform_key_value(platform_provider, vault_client=_NO_ROWS)
            if value:
                logger.info("vault_resolve_platform_key_from_config", provider=platform_provider,
                            tenant_id=tenant_id, seat_id=claims.get("seat_id"))
                return VaultResolveResponse(ok=True, found=True, credential_data={"api_key": value},
                                            error_code=None, error_message=None)
        return VaultResolveResponse(
            ok=True,
            found=False,
            credential_data=None,
            error_code=None,
            error_message=retrieved.error_message,
        )
    except (RecordUnreadable, VaultUnavailable):
        # The row is there and does not decrypt (500 record_unreadable), or the vault is
        # unreachable (503 unavailable); HttpVaultClient raises both, never found=False.
        raise
    except Exception as e:
        logger.error(
            "vault_resolve_error",
            credential_key=body.credential_key,
            principal_id=principal_id,
            error=str(e),
            exc_info=True,
        )
        return VaultResolveResponse(
            ok=False,
            found=False,
            credential_data=None,
            error_code="internal_error",
            error_message=str(e),
        )


def _platform_provider_key(credential_key: str) -> Optional[str]:
    """The provider whose platform key ``credential_key`` is (``openai_api_key`` is openai), else None."""
    from ....core.models.provider_keys import KNOWN_PROVIDERS

    key = (credential_key or "").strip()
    if key.endswith("_api_key") and key[: -len("_api_key")] in KNOWN_PROVIDERS:
        return key[: -len("_api_key")]
    return None


def _platform_key_refusal(tenant_id: Optional[str], provider: str) -> Optional[str]:
    """Why ``tenant_id`` may not have the platform's key for ``provider`` (its provider policy, from the record), else None."""
    from ....core.models.provider_policy import allowance_exhausted, get_provider_policy_record, record_effective

    if not tenant_id:
        return None
    policy = record_effective(get_provider_policy_record(), tenant_id)
    if not policy.allows(provider):
        return f"This organization does not use the platform's {provider} key"
    if policy.allowance is not None and policy.allowance.on_exhausted == "refuse" and allowance_exhausted(tenant_id, policy):
        return "This organization's allowance for the platform's model keys is used up"
    return None


def _is_worker_seat(claims: Dict[str, Any]) -> bool:
    """A worker seat's lease: the seats that make model calls for their tenant."""
    return claims.get("seat_role") == "worker"


def _operator_endpoints_for(tenant_id: Optional[str]) -> Dict[str, Any]:
    """The operator's model endpoints that ``tenant_id`` may use, with their sign-ins, from this process's settings."""
    from ....core.models.endpoint_store import load_operator_settings

    settings = load_operator_settings()
    document = settings.document()
    document["endpoints"] = [entry for entry in document["endpoints"]
                             if _platform_key_refusal(tenant_id, str(entry["name"])) is None]
    return document


class _NoVaultRows:
    """A vault client with no rows, so ``platform_key_value`` reads this process's configuration only."""

    def read_as_runtime(self, credential_key: str, *, tenant_id: Optional[str], project_id: Optional[str] = None):
        return None, ""


_NO_ROWS = _NoVaultRows()


_SEAT_WRITE_SCOPES = (CredentialScope.PRINCIPAL, CredentialScope.TENANT)


def _seat_write_refusal(key: str) -> Optional[str]:
    """Why no seat writes ``key`` (the platform's, or one only one reader may hold), else None."""
    from ....core.distributed.tenant_keys import (
        is_device_broker_credential, is_mcp_server_credential, is_platform_only_credential, is_provider_credential,
        is_tenant_kek_credential, is_webhook_secret_credential,
    )
    from ....core.security.lockbox import is_lockbox_entry_credential
    from ....core.security.lockbox_org import is_organization_entry_credential

    for refused, what in (
        (is_tenant_kek_credential, "this credential"),
        # Platform-shared ids live on the platform's rows whatever the writer's tenant; ``platform:`` ids are the platform's own.
        (is_platform_only_credential, "a platform credential"),
        (is_provider_credential, "a provider key"),
        (is_webhook_secret_credential, "a webhook signing secret"),
        (is_device_broker_credential, "the device broker key"),
        (is_mcp_server_credential, "a remote MCP server's key"),
        # Made and removed by the person through the lockbox, checked by the API.
        (is_lockbox_entry_credential, "a lockbox entry"),
        # Made and removed by the organization's admin through its lockbox.
        (is_organization_entry_credential, "an organization's lockbox entry"),
    ):
        if refused(key):
            return f"A seat cannot write {what}"
    return None


def _authorize_seat_write(principal: Principal, request: Request, credential_key: str,
                          requested_principal: Optional[str]) -> tuple:
    """(tenant, principal) a seat's write runs as; HTTPException when it may not write ``credential_key``."""
    _, tenant_id, own_principal_id = get_principal_context(principal)
    key = (credential_key or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="credential_key is required")
    if not tenant_id:
        raise HTTPException(status_code=403, detail="This token carries no tenant")
    refusal = _seat_write_refusal(key)
    if refusal:
        raise HTTPException(status_code=403, detail=refusal)
    principal_id = _resolve_as(own_principal_id, requested_principal, key)
    claims = getattr(principal, "claims", None) or {}
    if principal_id != own_principal_id:
        from ....core.security.user_grant_check import check_resolve_grant
        from ....core.security.user_grant_token import USER_GRANT_HEADER

        refusal = check_resolve_grant(
            request.headers.get(USER_GRANT_HEADER), tenant_id=tenant_id, principal_id=principal_id,
            lease_hash=claims.get("lease_hash"), credential_key=key, seat_id=claims.get("seat_id"),
            bundle_id=lease_bundle_id(principal),
        )
        if refusal:
            raise HTTPException(status_code=403, detail=refusal)
    return tenant_id, principal_id


class VaultOAuthRefreshRequest(BaseModel):
    """A user's OAuth token for one MCP server, which a worker seat asks the API to refresh."""
    server_id: str = Field(..., description="The MCP server the token is for", json_schema_extra={"example": "linear"})
    principal_id: str = Field(..., description="The user whose token it is; the running command's user grant names them",
                              json_schema_extra={"example": "acme-user"})
    project_id: Optional[str] = Field(None, description="The project the token belongs to; default when omitted",
                                      json_schema_extra={"example": "default"})


class VaultOAuthRefreshResponse(BaseModel):
    """Whether the user's stored token is current after the request."""
    ok: bool = Field(..., description="False when the refresh failed; error_message says why",
                     json_schema_extra={"example": True})
    refreshed: bool = Field(default=False, description="True when the stored token is not due any more: refreshed now, "
                                               "or already current", json_schema_extra={"example": True})
    expires_at: Optional[str] = Field(default=None, description="The stored token's expiry (ISO, UTC)",
                                      json_schema_extra={"example": "2026-10-31T18:00:00"})
    error_message: Optional[str] = Field(default=None, description="Why the refresh failed", json_schema_extra={"example": None})


_SEAT_WRITE_RESPONSES = {
    200: {"description": "Write answered (check 'ok')"},
    400: {"description": "Missing credential key or a refused scope"},
    401: {"description": "Invalid or missing seat lease"},
    403: {"description": "The credential, the principal or the grant is not this lease's to write"},
}


@router.post("/store", response_model=VaultWriteResponse, responses=_SEAT_WRITE_RESPONSES)
async def store_seat_credential(
    body: VaultStoreRequest,
    request: Request,
    principal: Principal = Depends(_get_seat_lease_principal),
):
    """
    Store a credential in the caller's tenant for a seat (vault lease).

    The tenant is the lease's. A lease stores for one of its tenant's
    principals under the running command's user grant.
    """
    if body.scope not in _SEAT_WRITE_SCOPES:
        raise HTTPException(status_code=400, detail="A seat stores principal or tenant credentials only")
    _enforce_bundle_space_seat(principal, body.credential_key, write=True)
    tenant_id, principal_id = _authorize_seat_write(principal, request, body.credential_key, body.principal_id)
    try:
        stored = get_vault_service().store_credential(
            credential_id=body.credential_key, credential_data=body.credential_data,
            credential_type=body.credential_type, scope=body.scope,
            principal_id=principal_id, tenant_id=tenant_id,
        )
    except Exception as e:
        logger.error("vault_seat_store_error", credential_key=body.credential_key, principal_id=principal_id,
                     tenant_id=tenant_id, error=str(e), error_type=type(e).__name__, exc_info=True)
        return VaultWriteResponse(ok=False, error_message=str(e))
    logger.info("vault_seat_store", credential_key=body.credential_key, principal_id=principal_id,
                tenant_id=tenant_id, scope=body.scope.value, stored=bool(stored))
    return VaultWriteResponse(ok=bool(stored), error_message=None if stored else "The vault did not store it")


@router.post("/delete", response_model=VaultWriteResponse, responses=_SEAT_WRITE_RESPONSES)
async def delete_seat_credential(
    body: VaultDeleteRequest,
    request: Request,
    principal: Principal = Depends(_get_seat_lease_principal),
):
    """
    Delete a credential from the caller's tenant for a seat (vault lease).

    The same rules as ``/store``; the vault deletes only a credential the
    principal owns or one with no owner.
    """
    _enforce_bundle_space_seat(principal, body.credential_key, write=True)
    tenant_id, principal_id = _authorize_seat_write(principal, request, body.credential_key, body.principal_id)
    try:
        deleted = get_vault_service().delete_credential(
            credential_id=body.credential_key, principal_id=principal_id, tenant_id=tenant_id,
        )
    except Exception as e:
        logger.error("vault_seat_delete_error", credential_key=body.credential_key, principal_id=principal_id,
                     tenant_id=tenant_id, error=str(e), error_type=type(e).__name__, exc_info=True)
        return VaultWriteResponse(ok=False, error_message=str(e))
    logger.info("vault_seat_delete", credential_key=body.credential_key, principal_id=principal_id,
                tenant_id=tenant_id, deleted=bool(deleted))
    return VaultWriteResponse(ok=bool(deleted), error_message=None if deleted else "Nothing deleted")


@router.post(
    "/oauth-refresh",
    response_model=VaultOAuthRefreshResponse,
    responses={
        200: {"description": "Answered (check 'ok' and 'refreshed')"},
        401: {"description": "Invalid or missing seat lease"},
        403: {"description": "Not a worker seat, or the grant does not name the principal"},
    },
)
async def refresh_seat_oauth_token(
    body: VaultOAuthRefreshRequest,
    request: Request,
    principal: Principal = Depends(_get_seat_lease_principal),
) -> VaultOAuthRefreshResponse:
    """
    Refresh a user's OAuth token for an MCP server, for a worker seat of the tenant.

    A seat cannot reach the token endpoint and holds no remote server's
    client, so the worker asks here, for the user whose call starts the
    instance, with that call's grant. Nothing is refreshed while the token is current.
    """
    from ....core.distributed.tenant_keys import is_platform_tenant_id
    from ....core.security.oauth_manager import get_oauth_manager, oauth_tokens_key, token_due
    from ....core.security.user_grant_check import check_resolve_grant
    from ....core.security.user_grant_token import USER_GRANT_HEADER

    _, tenant_id, _own = get_principal_context(principal)
    claims = getattr(principal, "claims", None) or {}
    if not _reads_mcp_credentials(claims):
        raise HTTPException(status_code=403, detail="Only a worker seat has OAuth tokens refreshed")
    if not tenant_id or is_platform_tenant_id(tenant_id):
        raise HTTPException(status_code=403, detail="No seat refreshes tokens without its tenant")
    token_key = oauth_tokens_key(body.server_id, tenant_id, body.project_id, body.principal_id)
    if token_key is None:
        raise HTTPException(status_code=400, detail="principal_id is required")
    refusal = check_resolve_grant(
        request.headers.get(USER_GRANT_HEADER), tenant_id=tenant_id, principal_id=body.principal_id,
        lease_hash=claims.get("lease_hash"), credential_key=token_key, seat_id=claims.get("seat_id"),
        bundle_id=lease_bundle_id(principal),
    )
    if refusal:
        raise HTTPException(status_code=403, detail=refusal)
    try:
        tokens, refreshed = await get_oauth_manager().refresh_if_due(
            body.server_id, body.principal_id, tenant_id, body.project_id, emit_auth_updated=False)
    except Exception as e:
        # The provider's answer (or the reconnect mark it set) reaches the person's call.
        logger.warning("vault_oauth_refresh_failed", server_id=body.server_id, principal_id=body.principal_id,
                       tenant_id=tenant_id, error=str(e)[:300], error_type=type(e).__name__)
        return VaultOAuthRefreshResponse(ok=False, error_message=str(e)[:500])
    if not tokens:
        return VaultOAuthRefreshResponse(ok=False, error_message="No token is stored for this user")
    if token_due(tokens.get("expires_at")):
        return VaultOAuthRefreshResponse(ok=False, expires_at=tokens.get("expires_at"),
                                         error_message="The token is due and has no refresh token")
    if refreshed:
        logger.info("vault_oauth_refreshed", server_id=body.server_id, principal_id=body.principal_id,
                    tenant_id=tenant_id, seat_id=claims.get("seat_id"))
    return VaultOAuthRefreshResponse(ok=True, refreshed=True, expires_at=tokens.get("expires_at"))


def _organization_read_refusal(tenant_id: str, credential_key: str, project_id: Optional[str], principal: str,
                                run_as_bundle: str, *, consumer: Optional[str] = None) -> str:
    """Why a worker seat may not read an organization's entry now, or "": the lockbox's own checks
    (``OrganizationLockbox.consent_refusal``) for the project the read is for. That project is the key's, or the
    request's for the row that serves every project, whose own key must then be one the project uses. The
    organization's read needs a server acting as the organization whose use an admin switched on there; a service
    principal's needs its share, for the bundle its verified grant marks the work as, and the server the read names
    (``consumer``): one acting as each caller, switched on there. Records only, never the row; a record that cannot
    be read refuses."""
    from ....core.security.lockbox import ALL_PROJECTS
    from ....core.security.lockbox_org import ORGANIZATION_ENTRY_PREFIX, OrganizationLockbox

    parts = credential_key.strip()[len(ORGANIZATION_ENTRY_PREFIX):].split(":")
    if len(parts) != 3 or parts[1] != tenant_id or not parts[0]:
        return "Not this organization's lockbox entry"
    entry, segment = parts[0], parts[2]
    project = (project_id or "").strip()
    if not project:
        return "The read names no project"
    if segment != ALL_PROJECTS and segment != project:
        return "That entry is another project's"
    try:
        why = OrganizationLockbox().consent_refusal(
            entry, tenant_id, project, principal, run_as_bundle=None if principal == "_org" else run_as_bundle,
            consumer=consumer)
    except Exception as exc:
        logger.error("vault_resolve_organization_records_unread", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return "The organization's lockbox records could not be read"
    return f"No use of this entry stands in {project} ({why})" if why else ""


def _reads_mcp_credentials(claims: Dict[str, Any]) -> bool:
    """Whether the seat is one that builds an MCP server's environment: a worker seat.

    The worker that ensures a server's seat reads the credential and sends
    it in the link's ``spawn``.
    """
    return bool(claims.get("seat_role") == WORKER_ROLE)


@dataclass(frozen=True)
class _EntryGuard:
    """What one seat lockbox route asks of the seat before it acts, and the words of its refusals."""
    #: 403 for a lease with no tenant, or the platform's.
    no_tenant: str
    #: The one seat role that may ask; None for any seat.
    seat_role: Optional[str] = None
    #: 403 for another role.
    wrong_role: str = ""
    #: Whether a wrong role is answered before a missing tenant, and whether it is logged (``event``).
    role_first: bool = False
    wrong_role_event: str = ""
    #: 400 for a blank principal (or a blank ``also_required`` value).
    missing: str = "principal_id is required"
    #: Refuse a principal that is no person (403). False where the lockbox answers ``not_a_person`` itself.
    persons_only: bool = True
    #: Whether that refusal names why (``platform``, ``seat``, ``service_principal``).
    names_why: bool = False


def _seat_entry_request(principal: Principal, request: Request, guard: _EntryGuard, *, entry: str,
                        principal_id: str, project_id: Optional[str],
                        also_required: Tuple[Optional[str], ...] = ()) -> Tuple[str, Dict[str, Any]]:
    """(tenant, lease claims) of a seat's request about a person's lockbox entry; HTTPException when it may not ask.

    The one guard of ``/entry-check``, ``/entry-state``, ``/entry-describe``
    and ``/entry-remove``: the lease carries a tenant that is not the
    platform's, the seat has the role ``guard`` names, the principal is
    given (and a person, where ``guard`` says), the entry's id is one, and
    the running command's user grant names the principal (checked as
    ``/resolve`` checks it for that person's entry row).
    """
    from ....core.distributed.tenant_keys import is_platform_tenant_id
    from ....core.security.lockbox import entry_vault_id, person_refusal
    from ....core.security.user_grant_check import check_resolve_grant
    from ....core.security.user_grant_token import USER_GRANT_HEADER

    _, tenant_id, _own = get_principal_context(principal)
    claims = getattr(principal, "claims", None) or {}

    def _role() -> None:
        if guard.seat_role is not None and claims.get("seat_role") != guard.seat_role:
            if guard.wrong_role_event:
                logger.warning(guard.wrong_role_event, entry=entry, tenant_id=tenant_id,
                               seat_id=claims.get("seat_id"), seat_role=claims.get("seat_role"))
            raise HTTPException(status_code=403, detail=guard.wrong_role)

    if guard.role_first:
        _role()
    if not tenant_id or is_platform_tenant_id(tenant_id):
        raise HTTPException(status_code=403, detail=guard.no_tenant)
    if not guard.role_first:
        _role()
    if not (principal_id or "").strip() or any(not (value or "").strip() for value in also_required):
        raise HTTPException(status_code=400, detail=guard.missing)
    if guard.persons_only:
        not_a_person = person_refusal(tenant_id, principal_id)
        if not_a_person:
            why = f" ({not_a_person})" if guard.names_why else ""
            raise HTTPException(status_code=403, detail=f"Only a person has lockbox entries{why}")
    try:
        entry_key = entry_vault_id(entry, tenant_id, principal_id, project_id or "default")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    refusal = check_resolve_grant(
        request.headers.get(USER_GRANT_HEADER), tenant_id=tenant_id, principal_id=principal_id,
        lease_hash=claims.get("lease_hash"), credential_key=entry_key, seat_id=claims.get("seat_id"),
        bundle_id=lease_bundle_id(principal),
    )
    if refusal:
        raise HTTPException(status_code=403, detail=refusal)
    return tenant_id, claims


# A worker seat, which starts a person's instance.
_ENTRY_CHECK_GUARD = _EntryGuard(
    seat_role=WORKER_ROLE, role_first=True,
    wrong_role="Only a worker seat has a lockbox entry checked",
    no_tenant="No seat checks an entry without its tenant")
# Any seat that runs a turn. The lockbox answers
# ``not_a_person`` for a principal that is none, so the route does not refuse it.
_ENTRY_STATE_GUARD = _EntryGuard(
    no_tenant="No seat asks an entry's state without its tenant", missing="principal_id and consumer are required",
    persons_only=False)
# A worker seat, where the agent's own lockbox tools run.
_WORKER_ENTRY_GUARD = _EntryGuard(
    seat_role=WORKER_ROLE, wrong_role="Only a worker seat describes or removes a person's entry",
    wrong_role_event="vault_entry_request_not_a_worker_seat", no_tenant="No seat asks about an entry without its tenant",
    names_why=True)


class VaultEntryCheckRequest(BaseModel):
    """A person's lockbox token entry, which a worker seat asks the API to check."""
    entry: str = Field(..., description="The entry's id (its template's)", json_schema_extra={"example": "github"})
    principal_id: str = Field(..., description="The person whose entry it is; the running command's user grant names them",
                              json_schema_extra={"example": "acme-user"})
    project_id: Optional[str] = Field(None, description="The project the entry is used in; default when omitted. Its own "
                                                        "entry is checked when it has one, else the one for every project",
                                      json_schema_extra={"example": "default"})


class VaultEntryCheckResponse(BaseModel):
    """How the check of a person's lockbox entry ended. It carries no token and no account name."""
    ok: bool = Field(..., description="True when the check ran and the provider accepted the token",
                     json_schema_extra={"example": True})
    outcome: str = Field(..., description="ok (the provider accepted the token), refused (it answered 401 and the entry "
                                          "now needs reconnecting), inconclusive (nothing changed) or not_checked (no "
                                          "token entry, or nothing to check it with)",
                         json_schema_extra={"example": "ok"})
    expires_at: Optional[str] = Field(default=None, description="The token's expiry as the provider reported it (ISO, UTC)",
                                      json_schema_extra={"example": "2026-12-31T00:00:00"})
    checked_at: Optional[str] = Field(default=None, description="When the provider answered (ISO, UTC)",
                                      json_schema_extra={"example": "2026-11-12T18:00:00"})
    error_message: Optional[str] = Field(default=None, description="Why the check decided nothing",
                                         json_schema_extra={"example": None})


@router.post(
    "/entry-check",
    response_model=VaultEntryCheckResponse,
    responses={
        200: {"description": "Answered (check 'outcome')"},
        400: {"description": "Missing entry or principal"},
        401: {"description": "Invalid or missing seat lease"},
        403: {"description": "Not a worker seat, not a person, or the grant does not name the principal"},
    },
)
async def check_seat_lockbox_entry(
    body: VaultEntryCheckRequest,
    request: Request,
    principal: Principal = Depends(_get_seat_lease_principal),
) -> VaultEntryCheckResponse:
    """
    Check a person's lockbox token entry with its provider, for a worker seat of the tenant.

    A seat reaches no provider and writes no entry, so the worker asks here,
    for the person whose call starts the instance, with that call's grant.
    The provider accepting the token records its account and expiry; a 401
    marks the entry as needing reconnect; anything else changes nothing.
    One check of an entry runs in five minutes; a second request within
    them is answered ``not_checked`` and reaches no provider.
    """
    from ....core.security.lockbox import CHECK_FLOOR_SECONDS, CHECK_INCONCLUSIVE, CHECK_OK, get_lockbox

    tenant_id, claims = _seat_entry_request(principal, request, _ENTRY_CHECK_GUARD, entry=body.entry,
                                            principal_id=body.principal_id, project_id=body.project_id)
    try:
        result = await get_lockbox().check(body.entry, tenant_id, body.project_id, body.principal_id,
                                           min_interval_seconds=CHECK_FLOOR_SECONDS)
    except Exception as e:
        logger.error("vault_entry_check_failed", entry=body.entry, principal_id=body.principal_id,
                     tenant_id=tenant_id, error=str(e)[:300], error_type=type(e).__name__, exc_info=True)
        return VaultEntryCheckResponse(ok=False, outcome=CHECK_INCONCLUSIVE,
                                       error_message=f"The check could not be run ({type(e).__name__})")
    logger.info("vault_entry_checked", entry=body.entry, principal_id=body.principal_id, tenant_id=tenant_id,
                seat_id=claims.get("seat_id"), outcome=result.outcome)
    return VaultEntryCheckResponse(ok=result.outcome == CHECK_OK, outcome=result.outcome,
                                   expires_at=result.expires_at, checked_at=result.checked_at,
                                   error_message=result.detail or None)


class VaultEntryStateRequest(BaseModel):
    """A person's lockbox entry and the consumer that would use it, which a seat asks the state of."""
    entry: str = Field(..., description="The entry's id", json_schema_extra={"example": "github"})
    consumer: str = Field(..., description="What would use it: an MCP server (mcp:{server}), the agent's own "
                                           "code in a chat's workspace (conversation:{id}) or one of the person's "
                                           "own workspaces (workspace:{id}), or a skills bundle (bundle:{bundle})",
                          json_schema_extra={"example": "mcp:github"})
    principal_id: str = Field(..., description="The person whose entry it is; the running command's user grant names them",
                              json_schema_extra={"example": "acme-user"})
    project_id: Optional[str] = Field(None, description="The project the entry would be used in; default when omitted",
                                      json_schema_extra={"example": "default"})


class VaultEntryStateResponse(BaseModel):
    """Whether the consumer could use the person's entry now. It carries nothing secret."""
    state: str = Field(..., description="connected, needs_connection (no entry), needs_reconnect (the entry is dead), "
                                        "needs_consent (the person has not allowed this consumer in this project), "
                                        "needs_scopes (the sign-in does not hold a scope a bundle needs) or "
                                        "not_a_person", json_schema_extra={"example": "connected"})
    kind: str = Field(default="", description="The entry's kind: sign_in or token; empty with no entry",
                      json_schema_extra={"example": "token"})
    scope: str = Field(default="", description="organization (it serves every project) or project (this project's own)",
                       json_schema_extra={"example": "organization"})
    segment: str = Field(default="", description="The project part of the entry's id: the project, or _all",
                         json_schema_extra={"example": "_all"})
    reason: str = Field(default="", description="Why it needs reconnecting, when it does; project_setting_off when "
                                                "the project does not let the agent's own code use anyone's entry; "
                                                "scopes_missing or scopes_not_recorded with needs_scopes",
                        json_schema_extra={"example": ""})
    revision: str = Field(default="", description="The entry's revision: a random id written each time its secret "
                                                  "is, so a call can name the entry it was checked against; "
                                                  "empty with no entry", json_schema_extra={"example": "9f2c41d0a7b34e6c8d15f0a2b6c7e811"})
    access: str = Field(default="", description="read or write: what the agent's own code or a skills bundle may "
                                                "do with the entry, when it is allowed; empty for any other consumer",
                        json_schema_extra={"example": ""})
    missing_scopes: List[str] = Field(default_factory=list, description="With needs_scopes: the scopes the consumer "
                                      "needs that the entry does not hold; empty otherwise",
                                      json_schema_extra={"example": []})


@router.post(
    "/entry-state",
    response_model=VaultEntryStateResponse,
    responses={
        200: {"description": "The state"},
        400: {"description": "Missing entry, consumer or principal"},
        401: {"description": "Invalid or missing seat lease"},
        403: {"description": "The grant does not name the principal, or the lease carries no tenant"},
    },
)
async def seat_lockbox_entry_state(
    body: VaultEntryStateRequest,
    request: Request,
    principal: Principal = Depends(_get_seat_lease_principal),
) -> VaultEntryStateResponse:
    """
    Whether a consumer could use a person's lockbox entry now, for a seat that has to decide whether to prompt.

    The answer is the state and what kind of entry it is, never a value: a
    worker seat asks before an MCP call and shows Connect, Allow or
    Reconnect without receiving a token. Asked for the person whose command
    the seat runs, with that command's grant.
    """
    from ....core.security.lockbox import get_lockbox

    tenant_id, _claims = _seat_entry_request(principal, request, _ENTRY_STATE_GUARD, entry=body.entry,
                                             principal_id=body.principal_id, project_id=body.project_id,
                                             also_required=(body.consumer,))
    # A bundle seat asks only as its own bundle, whatever consumer the request names.
    own_bundle = lease_bundle_id(principal)
    consumer = lockbox_uses.bundle_consumer(own_bundle) if own_bundle else body.consumer
    # Service-principal work only as the verified grant marks it, never by the principal's name.
    from ....core.security.user_grant_check import verified_run_as
    from ....core.security.user_grant_token import USER_GRANT_HEADER

    from ....core.security.user_grant_check import verified_maker

    grant = request.headers.get(USER_GRANT_HEADER)
    run_as = "" if own_bundle else verified_run_as(grant, tenant_id=tenant_id, principal_id=body.principal_id,
                                                   lease_hash=_claims.get("lease_hash"))
    # Work someone else made for the person is answered as work with no person (its verified grant's maker).
    maker = verified_maker(grant, tenant_id=tenant_id, principal_id=body.principal_id,
                           lease_hash=_claims.get("lease_hash"))
    found = await get_lockbox().state(body.entry, tenant_id, body.project_id, body.principal_id, consumer,
                                      run_as_bundle=run_as, maker=maker)
    return VaultEntryStateResponse(**found.to_dict())


class VaultEntryUseRequest(BaseModel):
    """A person's lockbox entry, which a bundle seat asks to use for the person whose command it runs."""
    entry: str = Field(..., description="The entry's id; the installed version's manifest names it under permissions.entries",
                       json_schema_extra={"example": "github"})
    principal_id: str = Field(..., description="The person whose entry it is; the running command's user grant names them",
                              json_schema_extra={"example": "acme-user"})
    project_id: Optional[str] = Field(None, description="The project the command runs in; default when omitted",
                                      json_schema_extra={"example": "default"})
    command_id: str = Field(default="", description="The running command, for the audit row",
                            json_schema_extra={"example": "0b9f6c0e-6f0e-4d3c-9d1e-0a4d6f7c2b11"})
    task_id: str = Field(default="", description="The command's task, for the audit row",
                         json_schema_extra={"example": "task-1"})
    conversation_id: str = Field(default="", description="The command's conversation, for the audit row",
                                 json_schema_extra={"example": "conv-1"})


class VaultEntryUseResponse(BaseModel):
    """What the bundle's code is given: the value when the state is connected, else why there is none."""
    state: str = Field(..., description="connected, needs_connection (no entry), needs_reconnect (the entry is dead), "
                                        "needs_consent (the person has not allowed this bundle in this project), "
                                        "needs_scopes (the sign-in does not hold a scope the bundle's manifest names "
                                        "for the entry) or not_a_person", json_schema_extra={"example": "connected"})
    value: Optional[str] = Field(default=None, description="A token entry's token, or a sign-in's access token (never "
                                                           "its refresh token); None unless the state is connected",
                                 json_schema_extra={"example": None})
    kind: str = Field(default="", description="The entry's kind: sign_in or token; empty with no entry",
                      json_schema_extra={"example": "token"})
    account: str = Field(default="", description="The account the entry acts as at its service",
                         json_schema_extra={"example": "octocat"})
    expires_at: Optional[str] = Field(default=None, description="When the value expires (ISO, UTC), when known",
                                      json_schema_extra={"example": "2026-12-31T00:00:00"})
    reason: str = Field(default="", description="Why it needs reconnecting, when it does; scopes_missing or "
                                                "scopes_not_recorded with needs_scopes; made_by_another with "
                                                "not_a_person when someone else made the work for the person",
                        json_schema_extra={"example": ""})
    missing_scopes: List[str] = Field(default_factory=list, description="With needs_scopes: the scopes the bundle's "
                                      "manifest names for the entry that the sign-in does not hold; empty otherwise",
                                      json_schema_extra={"example": []})
    title: str = Field(default="", description="What the screens call the entry's service",
                       json_schema_extra={"example": "GitHub"})
    bundle_id: str = Field(default="", description="The bundle the value is given to: the one the seat's lease serves",
                           json_schema_extra={"example": "crm-tools"})
    publisher: str = Field(default="", description="The organization that published that bundle",
                           json_schema_extra={"example": "acme"})
    hosts: List[str] = Field(default_factory=list, description="The hosts that bundle's code may reach",
                             json_schema_extra={"example": ["api.github.com"]})


# A bundle seat, which runs the bundle's code under the person's command.
_ENTRY_USE_GUARD = _EntryGuard(
    seat_role=BUNDLE_SEAT_ROLE, role_first=True,
    wrong_role="Only a bundle seat uses a person's entry for its bundle's code",
    wrong_role_event="vault_entry_use_not_a_bundle_seat", no_tenant="No seat uses an entry without its tenant",
    persons_only=False)


@router.post(
    "/entry-use",
    response_model=VaultEntryUseResponse,
    responses={
        200: {"description": "The state, with the value when it is connected"},
        400: {"description": "Missing entry or principal"},
        401: {"description": "Invalid or missing seat lease"},
        403: {"description": "Not a bundle seat, the installed version may not read the entry, or the running "
                             "command's grant does not hold for this person and bundle"},
        503: {"description": "The vault could not be read, or the use could not be recorded; nothing was given"},
    },
)
async def use_seat_lockbox_entry(
    body: VaultEntryUseRequest,
    request: Request,
    principal: Principal = Depends(_get_seat_lease_principal),
) -> VaultEntryUseResponse:
    """
    Give a tools bundle's code the value of a person's lockbox entry, for the person whose command its seat runs.

    The bundle is the one the seat's lease serves, never one the request
    names. The version of it the organization runs must name the entry in
    its manifest and declare the hosts its code reaches. The running
    command's user grant must name the person, be narrowed to that bundle
    and be bound to the lease, whatever the organization's grant mode. The
    person must have allowed the bundle in the project: until then the
    answer is ``needs_consent`` and no value. When the manifest names
    scopes for the entry and the stored sign-in does not hold them all,
    the answer is ``needs_scopes`` with those it lacks and nothing is read
    of the value. Each value given is an audit
    row naming the entry, the bundle and its version, the person and the
    command.
    """
    from ....core.distributed.redis_manager import get_sync_redis_client
    from ....core.security.lockbox import (
        REASON_MADE_BY_ANOTHER, STATE_NOT_A_PERSON, LockboxError, entry_services, get_lockbox,
    )
    from ....core.security.lockbox_bundles import asking_bundle
    from ....core.security.user_grant_check import MADE_BY_ANOTHER, resolve_grant_outcome
    from ....core.security.user_grant_token import USER_GRANT_HEADER

    tenant_id, claims = _seat_entry_request(principal, request, _ENTRY_USE_GUARD, entry=body.entry,
                                            principal_id=body.principal_id, project_id=body.project_id)
    bundle_id = lease_bundle_id(principal) or ""
    seat_id = claims.get("seat_id")
    # The grant is required here in every mode: it is what ties this read to the person's own command.
    try:
        outcome = await asyncio.to_thread(
            resolve_grant_outcome, request.headers.get(USER_GRANT_HEADER), tenant_id=tenant_id,
            principal_id=body.principal_id, lease_hash=claims.get("lease_hash"), bundle_id=bundle_id)
    except Exception as e:  # a check that cannot run is a failed check, never a pass
        logger.error("vault_entry_use_grant_check_error", entry=body.entry, bundle_id=bundle_id, tenant_id=tenant_id,
                     error=str(e)[:300], error_type=type(e).__name__, exc_info=True)
        outcome = f"check_error:{type(e).__name__}"
    if outcome in ("not_expected", MADE_BY_ANOTHER):
        # No grant is minted for this principal (it is no person), or the work was made for them by someone else:
        # no person's entry is used for it.
        logger.info("vault_entry_use_not_a_person", entry=body.entry, bundle_id=bundle_id, tenant_id=tenant_id,
                    principal_id=body.principal_id, seat_id=seat_id, outcome=outcome)
        return VaultEntryUseResponse(state=STATE_NOT_A_PERSON, bundle_id=bundle_id,
                                     reason=REASON_MADE_BY_ANOTHER if outcome == MADE_BY_ANOTHER else "")
    if outcome != "ok":
        logger.warning("vault_entry_use_grant_refused", entry=body.entry, bundle_id=bundle_id, tenant_id=tenant_id,
                       principal_id=body.principal_id, seat_id=seat_id, outcome=outcome)
        raise HTTPException(status_code=403, detail="A bundle uses a person's entry only under that person's own "
                                                    f"command (user grant: {outcome})")
    found = await asyncio.to_thread(asking_bundle, get_sync_redis_client("vault_entry_use"), tenant_id, bundle_id,
                                    body.entry)
    if not found.ok or not found.holds_value:
        # Only a tools bundle's code is given a value. A skills bundle's scripts never hold one: the workspace's
        # proxy adds it, so nothing that asks as one is answered here.
        reason = found.refusal or f"{bundle_id} is not a tools bundle: only a tools bundle's code is given an entry's value"
        logger.warning("vault_entry_use_bundle_refused", entry=body.entry, bundle_id=bundle_id, tenant_id=tenant_id,
                       seat_id=seat_id, reason=reason)
        raise HTTPException(status_code=403, detail=reason)
    try:
        used = await get_lockbox().use(
            body.entry, tenant_id, body.project_id, body.principal_id, lockbox_uses.bundle_consumer(bundle_id),
            parent_command_id=body.command_id, task_id=body.task_id, conversation_id=body.conversation_id,
            consumer_version=found.version)
    except (VaultUnavailable, LockboxError) as e:
        logger.error("vault_entry_use_failed", entry=body.entry, bundle_id=bundle_id, tenant_id=tenant_id,
                     principal_id=body.principal_id, error=str(e)[:300], error_type=type(e).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail=f"The entry could not be used ({type(e).__name__}); nothing was given")
    logger.info("vault_entry_use_answered", entry=body.entry, bundle_id=bundle_id, bundle_version=found.version,
                tenant_id=tenant_id, principal_id=body.principal_id, seat_id=seat_id, state=used.state)
    # What a card needs to name the service when there is no entry yet: its title and how an entry is made.
    service = (await asyncio.to_thread(entry_services, tenant_id)).get(body.entry) or {}
    kinds = [str(k) for k in service.get("kinds") or []]
    return VaultEntryUseResponse(
        state=used.state, value=used.value if used.ok else None, kind=used.kind or (kinds[0] if len(kinds) == 1 else ""),
        account=used.account, expires_at=used.expires_at, reason=used.reason, missing_scopes=list(used.missing_scopes),
        title=str(service.get("title") or body.entry), bundle_id=bundle_id, publisher=found.publisher,
        hosts=list(found.hosts))


class VaultEntryRequest(BaseModel):
    """A person's lockbox entry, which a worker seat asks about for the person whose command it runs."""
    entry: str = Field(..., description="The entry's id", json_schema_extra={"example": "github"})
    principal_id: str = Field(..., description="The person whose entry it is; the running command's user grant names them",
                              json_schema_extra={"example": "acme-user"})
    project_id: Optional[str] = Field(None, description="The project the command runs in; default when omitted",
                                      json_schema_extra={"example": "default"})


class VaultEntryDescribeResponse(BaseModel):
    """What the person's Lockbox view shows for the entry their project uses. It has no field for the value."""
    entry: str = Field(..., description="The entry's id", json_schema_extra={"example": "github"})
    title: str = Field(..., description="The service's name", json_schema_extra={"example": "GitHub"})
    state: str = Field(..., description="connected, needs_connection (no entry) or needs_reconnect (the entry is dead)",
                       json_schema_extra={"example": "connected"})
    kind: str = Field(default="", description="The entry's kind: sign_in or token; empty with no entry",
                      json_schema_extra={"example": "token"})
    scope: str = Field(default="", description="organization (it serves every project) or project (this project's own)",
                       json_schema_extra={"example": "organization"})
    project_id: Optional[str] = Field(default=None, description="The project of a project's own entry; null otherwise",
                                      json_schema_extra={"example": None})
    account: str = Field(default="", description="The account the entry acts as, as its provider named it",
                         json_schema_extra={"example": "ada-lovelace"})
    last4: str = Field(default="", description="A token's last four characters as stored when it was saved; "
                                               "empty for a sign-in", json_schema_extra={"example": "4f2a"})
    expires_at: Optional[str] = Field(default=None, description="When the entry expires, when its provider said",
                                      json_schema_extra={"example": None})
    checked_at: Optional[str] = Field(default=None, description="When a token was last checked with its provider",
                                      json_schema_extra={"example": "2026-11-13T17:40:00"})
    reconnect_reason: str = Field(default="", description="Why it needs reconnecting, when it does",
                                  json_schema_extra={"example": ""})
    uses: List[Dict[str, Any]] = Field(default_factory=list, description="What the person allowed to use the entry: "
                                       "consumer, project_id, allowed, on",
                                       json_schema_extra={"example": [{"consumer": "mcp:github", "project_id": "default",
                                                                       "allowed": True, "on": True}]})


class VaultEntryInstallation(BaseModel):
    """One account or organization an app's sign-in reaches."""
    account: str = Field(..., description="The account or organization the app is installed on",
                         json_schema_extra={"example": "acme-corp"})
    repositories: str = Field(default="", description="all: every repository there; selected: the ones chosen when "
                              "the app was installed; empty when the provider does not say",
                              json_schema_extra={"example": "selected"})


class VaultEntryReachResponse(BaseModel):
    """Where a person's app sign-in reaches. It has no field for the value."""
    known: bool = Field(..., description="False when there is nothing to say: the entry is no app's sign-in, it cannot "
                                         "be used, or the provider gave no answer", json_schema_extra={"example": True})
    title: str = Field(default="", description="The service's name", json_schema_extra={"example": "GitHub"})
    installations: List[VaultEntryInstallation] = Field(
        default_factory=list, description="The accounts the app is installed on that the sign-in can use; empty with "
        "known true when it is installed on none",
        json_schema_extra={"example": [{"account": "acme-corp", "repositories": "selected"}]})
    install_url: str = Field(default="", description="Where a person installs the app or adds repositories to it; "
                             "empty when the platform names no app",
                             json_schema_extra={"example": "https://github.com/apps/motet-acme/installations/new"})


class VaultEntryRemoveResponse(BaseModel):
    """What a removal asked by a worker seat did."""
    removed: bool = Field(..., description="True when an entry was removed; false when the person had none there",
                          json_schema_extra={"example": True})
    scope: str = Field(default="", description="Which entry was removed: organization (the one for every project) "
                                               "or project (this project's own)",
                       json_schema_extra={"example": "organization"})


_SEAT_ENTRY_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    400: {"description": "Missing entry or principal, or the lockbox refused the request"},
    401: {"description": "Invalid or missing seat lease"},
    403: {"description": "Not a worker seat, not a person, or the grant does not name the principal"},
}


@router.post(
    "/entry-describe",
    response_model=VaultEntryDescribeResponse,
    responses={200: {"description": "The entry as the person's Lockbox view shows it"}, **_SEAT_ENTRY_RESPONSES},
)
async def seat_lockbox_entry_describe(
    body: VaultEntryRequest,
    request: Request,
    principal: Principal = Depends(_get_seat_lease_principal),
) -> VaultEntryDescribeResponse:
    """
    What a person's Lockbox view shows for one entry, for a worker seat running that person's command.

    The state, the kind, the account the entry acts as, a token's stored
    last four and what uses it, in the command's project. Never a value,
    and nothing computed from one: the agent's own lockbox tools answer the
    person with it.
    """
    from ....core.security.lockbox import get_lockbox

    tenant_id, _claims = _seat_entry_request(principal, request, _WORKER_ENTRY_GUARD, entry=body.entry,
                                             principal_id=body.principal_id, project_id=body.project_id)
    described = await get_lockbox().describe(body.entry, tenant_id, body.project_id, body.principal_id)
    return VaultEntryDescribeResponse(**described.to_dict())


@router.post(
    "/entry-reach",
    response_model=VaultEntryReachResponse,
    responses={200: {"description": "Where the sign-in reaches, or that it is not known"}, **_SEAT_ENTRY_RESPONSES},
)
async def seat_lockbox_entry_reach(
    body: VaultEntryRequest,
    request: Request,
    principal: Principal = Depends(_get_seat_lease_principal),
) -> VaultEntryReachResponse:
    """
    Where a person's app sign-in reaches, for a worker seat running that person's command.

    The accounts the app is installed on, as the provider lists them for
    the sign-in now, and the app's install link. Never a value: the agent
    reads it beside the service's tool results, which leave out what the
    app was not given without saying so.
    """
    from ....core.security.lockbox import get_lockbox

    tenant_id, _claims = _seat_entry_request(principal, request, _WORKER_ENTRY_GUARD, entry=body.entry,
                                             principal_id=body.principal_id, project_id=body.project_id)
    found = await get_lockbox().reach(body.entry, tenant_id, body.project_id, body.principal_id)
    if found is None:
        return VaultEntryReachResponse(known=False)
    return VaultEntryReachResponse(
        known=True, title=found.title, install_url=found.install_url,
        installations=[VaultEntryInstallation(**item.to_dict()) for item in found.installations])


@router.post(
    "/entry-remove",
    response_model=VaultEntryRemoveResponse,
    responses={200: {"description": "Whether an entry was removed, and which"}, **_SEAT_ENTRY_RESPONSES},
)
async def seat_lockbox_entry_remove(
    body: VaultEntryRequest,
    request: Request,
    principal: Principal = Depends(_get_seat_lease_principal),
) -> VaultEntryRemoveResponse:
    """
    Remove the entry a person's project uses, for a worker seat running that person's command.

    The project's own entry when it has one, else the person's entry for
    every project. A sign-in is revoked at its provider when it can be, and
    what the entry served is asked for again.
    """
    from ....core.security.lockbox import LockboxError, get_lockbox

    tenant_id, claims = _seat_entry_request(principal, request, _WORKER_ENTRY_GUARD, entry=body.entry,
                                            principal_id=body.principal_id, project_id=body.project_id)
    try:
        scope = await get_lockbox().remove_in_use(body.entry, tenant_id, body.project_id, body.principal_id)
    except LockboxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("vault_entry_removed_for_seat", entry=body.entry, principal_id=body.principal_id, tenant_id=tenant_id,
                project_id=body.project_id, seat_id=claims.get("seat_id"), removed=scope is not None,
                scope=scope or "")
    return VaultEntryRemoveResponse(removed=scope is not None, scope=scope or "")


class VaultRecordResponse(BaseModel):
    """The answer to one vault record operation."""
    result: Any = Field(
        default=None,
        description="The operation's result: a row (ciphertext and metadata fields) or null for get, "
        "a boolean for put, delete and exists, a list of [home, credential_id] pairs for list, "
        "a tenant id or null for locate",
        json_schema_extra={"example": {"home": "acme", "credential_id": "zoom_oauth",
                                       "encrypted_data": "mv1.3f9c21aa.q0Zk...", "metadata": {"scope": "principal"},
                                       "expires_at": None}},
    )


_RECORD_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    200: {"description": "The operation ran; see result"},
    400: {"description": "The body is not a known record operation"},
    401: {"description": "Missing or invalid X-Motet-Vault-Record signature"},
    503: {"description": "This API has no vault database"},
}


# The vault record is served only by the internal app
# (``motet.interfaces.internal_http``, ``MOTET_VAULT_RECORD_PORT``), which is
# not published outside the platform's network; the public app never mounts it.
record_router = APIRouter(prefix="/api/v1/vault", tags=["vault"])


@record_router.post("/record", response_model=VaultRecordResponse, responses=_RECORD_RESPONSES)
async def vault_record(request: Request) -> VaultRecordResponse:
    """
    Run one vault record operation for a process that holds the master key but no database URL.

    The body is JSON ``{"op": "get"|"put"|"delete"|"list"|"locate"|"exists", ...}``
    (see ``ApiVaultRecord``), signed in ``X-Motet-Vault-Record`` with a key
    derived from the vault master key. Rows travel as ciphertext; the
    caller's vault service does the rest (tenant rules, Valkey copy, events).
    """
    import json as _json

    from ....core.security.vault_record import (
        RECORD_AUTH_HEADER,
        ApiVaultRecord,
        get_vault_record,
        serve_record_request,
        verify_record_request,
    )

    body = await request.body()
    if not verify_record_request(request.headers.get(RECORD_AUTH_HEADER), body):
        logger.warning("vault_record_signature_refused", client=getattr(request.client, "host", None))
        raise HTTPException(status_code=401, detail="Invalid vault record signature")
    try:
        record = get_vault_record()
    except Exception as exc:
        logger.error("vault_record_unavailable_on_api", error=str(exc))
        raise HTTPException(status_code=503, detail="This API has no vault database") from exc
    if isinstance(record, ApiVaultRecord):
        # An API whose own record is another API would forward in a loop.
        raise HTTPException(status_code=503, detail="This API has no vault database")
    try:
        payload = _json.loads(body or b"{}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="The body is not JSON") from exc
    try:
        result = await asyncio.to_thread(serve_record_request, record, payload)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Not a vault record operation: {exc}") from exc
    return VaultRecordResponse(result=result)


# Export the routers
__all__ = ["record_router", "router"]

