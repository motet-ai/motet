"""
Motet - Vault Mcp Integration

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Vault MCP Integration for the Motet distributed framework.
    Provides credential injection for MCP servers from vault storage.

    What a server reads from the vault follows from its ``server.yaml``
    ``auth`` (``credential_mapping_for``): the keys ``credential_keys``
    names, else for an ``oauth2`` server the calling user's tokens and the
    platform's OAuth client, for an ``api_key`` server the key its
    ``vault_credential_key`` names. A server without ``auth`` reads
    nothing. ``get_service_auth_config`` returns a server's ``auth``
    for the OAuth prompt flow.

    A server that acts as each caller reads that person's lockbox entry,
    and only through ``Lockbox.use``: ``person_entry`` names the entry
    (``auth.entry`` with ``auth.from: person``, or an ``oauth2`` server's
    own id). The worker that starts the person's instance reads it
    (``mcp.credentials``); nothing here reads a person's token row for it
    (``mcp_credentials(person_entry_read=True)`` leaves it out), and a
    ``from: person`` server has no vault key at all, so there is nothing
    to fall back to.

    A server installed to act as the organization names the organization's
    own lockbox entry (``auth.entry`` with ``auth.from: organization``):
    ``organization_entry`` names it, and ``organization_entry_servers``
    lists such servers by entry for the organization's lockbox. Such a
    server reads no vault key of its own. A server whose key is its own row
    (``mcp_server:{id}:key``, no ``auth.entry``) reads it, and each
    read is an audit row (owner the organization, consumer ``mcp:{id}``);
    a read that cannot be recorded leaves the key unread.

    ``describe_environment`` answers the same question without a value:
    which variables a server's credentials fill for a caller, whether
    each is set, and whose credential fills it.

Dependencies:
    - typing: Type hints and annotations
    - pydantic: Data validation
    - motet.core.bundles.mcp_installs: the platform's servers and their ``auth``, and a tenant's installs
    - motet.core.mcp.remote_servers: a tenant remote server's ``auth``
    - vault_client: Vault credential access
    - vault_service: Credential types and scopes

Usage:
    from motet.core.security.vault_mcp_integration import (
        VaultMCPIntegration,
        get_service_auth_config
    )
    
    # Get auth config for a service
    auth_config = get_service_auth_config("google_workspace")
    if auth_config and auth_config.get("type") == "oauth2":
        # Service requires OAuth authorization
        pass

Notes:
    - Provides credential injection for MCP servers
    - Supports OAuth and API key credentials
    - ``auth`` is read from the platform's published mcp bundles
      (``mcp_installs.server_definitions``), else, for the caller's tenant,
      from its own remote server (``remote_servers.remote_auth_config``: a
      key server reads ``mcp_server:{server}:key`` into
      ``MOTET_REMOTE_MCP_CREDENTIAL``)
    - OAuth tokens are read only at the calling user's key
      (oauth:tokens:{server}:{tenant}:{project}:{principal})
    - get_service_auth_config for OAuth prompt flow
    - ``mcp_credentials`` / ``get_mcp_credentials_from_vault`` also say why
      each credential the server did not get was not read (``missing``:
      "" when absent, else the vault client's refusal); a worker starts
      no instance whose required credential is missing and fails the call with it. A
      vault that cannot be read raises ``VaultUnavailable`` from these and
      from ``get_mcp_environment_variables``, never an empty environment
    - Integrates with distributed architecture
    - ``describe_environment`` says, for each variable a server's
      credentials fill, whether it is set and which credential fills it
      (a person's lockbox entry, the organization's key, the platform's).
      It reads a person's entry through the lockbox's describe-only paths
      and every other row by its metadata, so it returns no value, writes
      no audit row and asks for no consent. ``POST
      /api/v1/vault/mcp/environment`` answers with it; a platform variable
      is listed only for a platform admin. It runs where the vault is
      held, never on a seat.
    - No MCP server is handed a model provider key (the platform's or a
      tenant's ``provider:*``): model calls go through the model commands.
      ``provider:*`` ids are skipped like platform-only ids.
"""


from typing import Dict, Any, Optional, List
from pydantic import BaseModel
import structlog

from motet.core.distributed.tenant_keys import (
    is_platform_only_credential, is_provider_credential, is_tenant_kek_credential, is_webhook_secret_credential,
)

from .vault_client import VaultClient, get_vault_client
from .vault_record import PLATFORM_HOME
from .vault_service import CredentialAccessRequest, CredentialType, CredentialScope

def _resolve_vault_client() -> VaultClient:
    """Return the vault client for this process.

    In lease mode (a seat, MOTET_VAULT_RESOLVE_URL set) it is HttpVaultClient,
    which resolves credentials via the cloud API with the seat's lease.
    A process that holds the vault master key uses the standard VaultClient
    with direct envelope encryption.
    """
    return get_vault_client()

from .oauth_manager import (
    _make_oauth_client_credentials_key,
    oauth_tokens_base_key,
    oauth_tokens_key,
)
from motet.core.commands.base import CommandContext

logger = structlog.get_logger(__name__)


class MCPCredentials(BaseModel):
    """What the vault gave an MCP server, and why each credential it did not give was not read."""
    env: Dict[str, str] = {}
    # Mapping key to why it was not read: "" when it is not there, else the refusal or failure.
    missing: Dict[str, str] = {}
    # The OAuth access token's expiry (ISO, UTC) when an ``oauth:tokens:*`` row was read and has one.
    oauth_expires_at: Optional[str] = None


# Whose credential fills a variable.
WHOSE_PERSON = "person"
WHOSE_ORGANIZATION = "organization"
WHOSE_PLATFORM = "platform"
# The kind of credential that fills a variable, beside a lockbox entry's own kinds (``token``, ``sign_in``).
CREDENTIAL_KIND_KEY = "key"
CREDENTIAL_KIND_OAUTH_CLIENT = "oauth_client"
# Why a variable is not set.
MISSING_NOT_CONNECTED = "not_connected"
MISSING_NOT_ALLOWED = "not_allowed"
MISSING_NEEDS_RECONNECT = "needs_reconnect"
MISSING_NOT_SET_UP = "not_set_up"
MISSING_NOT_A_PERSON = "not_a_person"


class MCPVariableDescription(BaseModel):
    """One environment variable a server's credentials fill: whether it is set and which credential fills it.

    It has no field for a value. ``last4`` and ``account`` are what the
    lockbox keeps beside a person's own entry; nothing here is computed
    from a secret.
    """
    name: str
    is_set: bool
    # Why not, when it is not set: one of the ``MISSING_*`` reasons.
    reason: str = ""
    # Whose credential fills it, or would: ``person``, ``organization`` or ``platform``.
    whose: str = ""
    # ``token`` or ``sign_in`` (a person's entry), ``key`` or ``oauth_client``.
    kind: str = ""
    # A person's lockbox entry, by its id.
    entry: str = ""
    # A person's entry: ``organization`` (it serves every project) or ``project`` (this project's own).
    scope: str = ""
    last4: str = ""
    account: str = ""


def oauth_client_env_names(mcp_server_id: str) -> List[str]:
    """The variables an OAuth client row fills for a server: ``{SERVER}_OAUTH_CLIENT_ID`` and ``_SECRET``."""
    prefix = mcp_server_id.upper().replace('-', '_')
    return [f"{prefix}_OAUTH_CLIENT_ID", f"{prefix}_OAUTH_CLIENT_SECRET"]


class MCPCredentialMapping(BaseModel):
    """Mapping between MCP server and vault credentials."""
    mcp_server_id: str
    credential_keys: List[str]
    credential_types: List[CredentialType]
    required_scopes: List[CredentialScope]


def person_entry(server_id: str, auth: Any) -> Optional[str]:
    """The lockbox entry a server uses as each caller, or None for a server that acts as no person.

    ``auth.entry`` when ``auth.from`` is ``person``; an ``oauth2`` server's
    own id (its users' sign-in). ``auth`` is the server's ``auth`` as a
    mapping or as the settings model's ``ServiceAuthConfig``.
    """
    if auth is None:
        return None
    if isinstance(auth, dict):
        kind, entry, whose = auth.get("type"), auth.get("entry"), auth.get("from") or auth.get("entry_from")
    else:
        kind, entry, whose = getattr(auth, "type", None), getattr(auth, "entry", None), getattr(auth, "entry_from", None)
    kind = str(getattr(kind, "value", kind) or "")
    if whose == "person" and str(entry or "").strip():
        return str(entry).strip()
    return server_id if kind == "oauth2" else None


def person_entry_servers(tenant_id: str) -> Dict[str, List[Dict[str, str]]]:
    """The servers an organization installed that act as each caller, by the lockbox entry they ask for.

    ``{entry: [{"server_id", "title"}]}``, each list sorted by server id:
    the servers a person can allow to use that entry. Read from the
    organization's installs projection; a server with no ``auth``, or one
    that signs in with the organization's key, asks for no entry.
    """
    from motet.core.bundles.mcp_installs import installed_mcp_services
    from motet.core.mcp.gallery import display_name
    from motet.core.mcp.remote_servers import is_remote, remote_auth_config
    from motet.core.mcp.tenant_servers import is_tenant_stdio, tenant_auth_config

    asking: Dict[str, List[Dict[str, str]]] = {}
    for server_id, installed in sorted(installed_mcp_services(tenant_id).items()):
        server = dict(installed.get("config") or {})
        if is_remote(server):
            auth: Any = remote_auth_config(server_id, server)
        elif is_tenant_stdio(server):
            auth = tenant_auth_config(server_id, server)
        else:
            auth = server.get("auth")
        entry = person_entry(server_id, auth if isinstance(auth, dict) else None)
        if entry:
            asking.setdefault(entry, []).append({"server_id": server_id, "title": display_name(server_id, server)})
    return asking


def organization_entry(auth: Any) -> Optional[str]:
    """The organization's lockbox entry a server reads as the organization (``auth.entry`` with ``auth.from:
    organization``), or None. ``auth`` is the server's ``auth`` as a mapping or as ``ServiceAuthConfig``."""
    from motet.core.mcp.server_config import ENTRY_FROM_ORGANIZATION, entry_from_of

    if auth is None:
        return None
    entry = auth.get("entry") if isinstance(auth, dict) else getattr(auth, "entry", None)
    if entry_from_of(auth) == ENTRY_FROM_ORGANIZATION and str(entry or "").strip():
        return str(entry).strip()
    return None


def organization_entry_servers(tenant_id: str) -> Dict[str, List[Dict[str, str]]]:
    """The servers an organization installed to act as the organization, by the entry they read.

    ``{entry: [{"server_id", "title"}]}``, each list sorted by server id:
    the servers whose use of the organization's entry an admin switches.
    """
    from motet.core.bundles.mcp_installs import installed_mcp_services
    from motet.core.mcp.gallery import display_name

    asking: Dict[str, List[Dict[str, str]]] = {}
    for server_id, installed in sorted(installed_mcp_services(tenant_id).items()):
        server = dict(installed.get("config") or {})
        auth = server.get("auth")
        entry = organization_entry(auth if isinstance(auth, dict) else None)
        # One instance per project, or it acts as nobody (``MCPInstanceConfig`` refuses any other).
        if entry and str(server.get("visibility") or "project") == "project":
            asking.setdefault(entry, []).append({"server_id": server_id, "title": display_name(server_id, server)})
    return asking


def is_server_key(credential_id: Optional[str]) -> bool:
    """True for a server's own key row (``mcp_server:{id}:key``): an organization entry used by that one server."""
    text = (credential_id or "").strip()
    return text.startswith("mcp_server:") and text.endswith(":key")


def _server_key_read_recorded(server_id: str, credential_id: str, context: Any) -> bool:
    """Write the audit row of a read of a server's own key: the organization as owner, ``_org`` as the principal it
    was used as, ``mcp:{server}`` as the consumer. False when it cannot be written (logged)."""
    from motet.core.audit.events import record_entry_use
    from motet.core.security.lockbox import ORGANIZATION_PRINCIPAL

    tenant = str(getattr(context, "tenant_id", "") or "")
    try:
        record_entry_use(tenant_id=tenant, principal_id=ORGANIZATION_PRINCIPAL,
                         project_id=str(getattr(context, "project_id", "") or ""), entry=credential_id,
                         kind="server_key", consumer=f"mcp:{server_id}", scope="organization",
                         task_id=str(getattr(context, "task_id", "") or ""), owner="organization")
        return True
    except Exception as exc:
        logger.error("mcp_server_key_read_not_recorded", tenant_id=tenant, server_id=server_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return False


def credential_mapping_for(mcp_server_id: str, auth: Optional[Dict[str, Any]]) -> Optional[MCPCredentialMapping]:
    """The vault keys an MCP server reads, from its ``server.yaml`` ``auth``; None for a server without one.

    ``auth.credential_keys`` names them, in order. Without it, ``oauth2``
    reads the calling user's tokens (``oauth:tokens:{server}``, at the
    user's key) and the platform's OAuth client
    (``oauth:client_credentials:{server}``), and ``api_key`` the key
    ``vault_credential_key`` names (``{server}_api_key`` when it names none).
    """
    kind = str((auth or {}).get("type") or "")
    if kind not in ("oauth2", "api_key"):
        return None
    if kind == "api_key" and ((auth or {}).get("from") or (auth or {}).get("entry_from")) in (
            WHOSE_PERSON, WHOSE_ORGANIZATION):
        # A lockbox entry, each caller's (``Lockbox.use``) or the organization's (``OrganizationLockbox.use``): no
        # vault key of the server's, none to fall back to.
        return MCPCredentialMapping(mcp_server_id=mcp_server_id, credential_keys=[], credential_types=[],
                                    required_scopes=[CredentialScope.PRINCIPAL])
    keys = [str(k).strip() for k in (auth or {}).get("credential_keys") or [] if str(k).strip()]
    if not keys and kind == "oauth2":
        keys = [oauth_tokens_base_key(mcp_server_id), _make_oauth_client_credentials_key(mcp_server_id)]
    if not keys:
        keys = [str((auth or {}).get("vault_credential_key") or "").strip() or f"{mcp_server_id}_api_key"]
    return MCPCredentialMapping(
        mcp_server_id=mcp_server_id,
        credential_keys=keys,
        credential_types=[CredentialType.OAUTH_TOKEN if k.startswith("oauth:") else CredentialType.API_KEY
                          for k in keys],
        required_scopes=([CredentialScope.PRINCIPAL, CredentialScope.TENANT, CredentialScope.GLOBAL]
                         if kind == "oauth2" else [CredentialScope.PRINCIPAL]),
    )


class VaultMCPIntegration:
    """
    Integration layer between vault service and MCP tools.
    
    Features:
    - Automatic credential injection for MCP servers
    - Environment variable mapping for MCP compatibility
    - Principal-based access control
    - Audit logging for MCP credential access
    """
    
    def __init__(self, vault_client: Optional[VaultClient] = None):
        self.vault_client = vault_client or _resolve_vault_client()

    def credential_mapping(self, mcp_server_id: str, tenant_id: Optional[str] = None) -> Optional[MCPCredentialMapping]:
        """What the vault holds for a server, from its ``auth`` (``credential_mapping_for``); None without one."""
        return credential_mapping_for(mcp_server_id, get_service_auth_config(mcp_server_id, tenant_id))

    def mcp_credentials(
        self,
        mcp_server_id: str,
        context: CommandContext,
        *,
        include_platform_credentials: bool = True,
        person_entry_read: bool = False,
    ) -> MCPCredentials:
        """The MCP server's environment from the vault, and why each credential it did not get was not read.

        ``person_entry_read`` True leaves the calling user's token row out:
        the caller has read the person's entry through ``Lockbox.use``.

        An ``oauth:tokens:*`` mapping entry reads only the calling user's
        key, ``oauth:tokens:{server}:{tenant}:{project}:{principal}``; a
        context without a tenant or principal gets no OAuth token. OAuth
        client credentials read ``oauth:client_credentials:{server}``; any
        other entry reads its key as written. ``include_platform_credentials``
        False skips platform-only ids (platform-shared provider keys and
        ``platform:…``) and tenant KEKs, for a caller that may not read them.
        Raises what the vault client raises (an unreadable row).
        """
        mapping = self.credential_mapping(mcp_server_id, context.tenant_id)
        if not mapping:
            logger.warning("No credential mapping found for MCP server",
                          mcp_server_id=mcp_server_id)
            return MCPCredentials()
        
        env_vars: Dict[str, str] = {}
        missing: Dict[str, str] = {}
        oauth_expires_at: Optional[str] = None
        principal_id = context.principal_id
        tenant_id = context.tenant_id
        project_id = context.project_id
        
        logger.info("🔑 Vault credential lookup context",
                   mcp_server_id=mcp_server_id,
                   principal_id=principal_id or "(empty)",
                   tenant_id=tenant_id or "(empty)",
                   project_id=project_id or "(empty)")
        
        # Retrieve credentials from vault
        for i, base_credential_key in enumerate(mapping.credential_keys):
            credential_type = mapping.credential_types[i] if i < len(mapping.credential_types) else CredentialType.CUSTOM
            
            keys_to_try = []
            # An OAuth tokens key is read at the calling user's key
            is_oauth_tokens = (
                base_credential_key.startswith("oauth:tokens:") or
                base_credential_key == "oauth:tokens"
            )
            is_oauth_client = base_credential_key.startswith("oauth:client_credentials:")
            
            if is_oauth_tokens and person_entry_read:
                continue  # the person's entry was read through the lockbox
            if is_oauth_tokens:
                # OAuth tokens: the calling user's key only, never a broader one
                user_key = oauth_tokens_key(mcp_server_id, tenant_id, project_id, principal_id)
                keys_to_try = [user_key] if user_key else []
                logger.info("🔑 OAuth token key",
                           mcp_server_id=mcp_server_id,
                           credential_key=user_key or "(no user)",
                           tenant_id=tenant_id or "(empty)",
                           project_id=project_id or "(empty)",
                           principal_id=principal_id or "(empty)")
            elif is_oauth_client:
                # OAuth client credentials - use helper function
                keys_to_try.append(_make_oauth_client_credentials_key(mcp_server_id))
            else:
                # Non-OAuth credentials - use original key
                keys_to_try.append(base_credential_key)
            
            # A tenant's provider keys reach model commands only, never an MCP server.
            keys_to_try = [key for key in keys_to_try
                           if not is_provider_credential(key) and not is_webhook_secret_credential(key)]
            if not include_platform_credentials:
                keys_to_try = [
                    key for key in keys_to_try
                    if not (is_platform_only_credential(key) or is_tenant_kek_credential(key))
                ]

            # Try each key until we find credentials
            credential_data = None
            found_key = None
            for credential_key in keys_to_try:
                credential_data = self.vault_client.get_credential(
                    credential_key=credential_key,
                    context=context,
                    credential_type=credential_type,
                    required_scopes=mapping.required_scopes
                )
                if credential_data:
                    found_key = credential_key
                    break
            
            if credential_data:
                if found_key is None:
                    logger.error(
                        "Credential data present but found_key is None",
                        mcp_server_id=mcp_server_id,
                        principal_id=principal_id,
                        tenant_id=tenant_id,
                    )
                    continue
                if is_server_key(found_key) and not _server_key_read_recorded(mcp_server_id, found_key, context):
                    # Every read of the organization's key for its server is an audit row; one that cannot be
                    # recorded is not used.
                    missing[base_credential_key] = "its read could not be recorded"
                    continue
                if is_oauth_tokens and credential_data.get("expires_at"):
                    oauth_expires_at = str(credential_data["expires_at"])
                # Map credential data to environment variables
                env_vars.update(self._map_credential_to_env_vars(
                    found_key, credential_data, mcp_server_id, tenant_id=tenant_id
                ))
                logger.debug("Found credential for MCP server",
                           mcp_server_id=mcp_server_id,
                           credential_key=found_key,
                           principal_id=principal_id,
                           tenant_id=tenant_id)
            else:
                # Why: the client's own account of its last miss (a refusal, an unreachable vault), or
                # no key this caller may read; "" is a credential that is simply not there.
                reason = (getattr(self.vault_client, "last_failure", "") or "") if keys_to_try else \
                    "no key this caller may read"
                missing[base_credential_key] = str(reason)
                logger.warning("Credential not found in vault",
                              reason=str(reason) or "not found",
                              mcp_server_id=mcp_server_id,
                              base_credential_key=base_credential_key,
                              keys_tried=keys_to_try,
                              principal_id=principal_id,
                              tenant_id=tenant_id)
        
        logger.info("Retrieved MCP environment variables from vault",
                   mcp_server_id=mcp_server_id,
                   principal_id=principal_id,
                   tenant_id=tenant_id,
                   env_var_count=len(env_vars))
        
        return MCPCredentials(env=env_vars, missing=missing, oauth_expires_at=oauth_expires_at)

    def get_mcp_environment_variables(
        self,
        mcp_server_id: str,
        context: CommandContext,
        *,
        include_platform_credentials: bool = True,
    ) -> Dict[str, str]:
        """The MCP server's environment from the vault (``mcp_credentials``); raises when the vault cannot be read."""
        try:
            return self.mcp_credentials(
                mcp_server_id, context, include_platform_credentials=include_platform_credentials,
            ).env
        except Exception as e:
            # Never {}: an empty environment would start the server as if it had no credentials.
            logger.error("mcp_environment_vault_read_failed",
                        mcp_server_id=mcp_server_id,
                        principal_id=context.principal_id,
                        tenant_id=context.tenant_id,
                        error=str(e),
                        error_type=type(e).__name__)
            raise
    
    async def describe_environment(
        self,
        mcp_server_id: str,
        context: CommandContext,
        *,
        include_platform_credentials: bool = False,
    ) -> List[MCPVariableDescription]:
        """Each variable the server's credentials fill for this caller: whether it is set and whose credential fills it.

        The same keys ``mcp_credentials`` reads, in the same order, and no
        value: a person's entry is asked through ``Lockbox.state`` and
        ``Lockbox.describe`` (no use is recorded and no consent asked), and
        every other row by its metadata (``readable_row``). A variable only
        a platform credential fills is listed when
        ``include_platform_credentials`` is True; a tenant's provider keys,
        webhook secrets and key-encryption keys never are. A server with no
        ``auth`` answers an empty list. Raises what a vault that cannot be
        read raises.
        """
        import asyncio

        auth = await asyncio.to_thread(get_service_auth_config, mcp_server_id, context.tenant_id)
        mapping = credential_mapping_for(mcp_server_id, auth)
        if mapping is None:
            return []
        auth = auth or {}
        env_var = str(auth.get("env_var") or "").strip()
        variables: Dict[str, MCPVariableDescription] = {}
        for base_key in mapping.credential_keys:
            if base_key.startswith("oauth:tokens:") or base_key == "oauth:tokens":
                continue  # the calling person's sign-in: described below, through the lockbox
            is_client = base_key.startswith("oauth:client_credentials:")
            key = _make_oauth_client_credentials_key(mcp_server_id) if is_client else base_key
            if is_provider_credential(key) or is_webhook_secret_credential(key) or is_tenant_kek_credential(key):
                continue
            platform_only = is_platform_only_credential(key)
            if platform_only and not include_platform_credentials:
                continue
            names = oauth_client_env_names(mcp_server_id) if is_client else ([env_var] if env_var else [])
            row = await asyncio.to_thread(self._readable_row, key, context, mapping.required_scopes) if names else None
            kind = CREDENTIAL_KIND_OAUTH_CLIENT if is_client else CREDENTIAL_KIND_KEY
            for name in names:
                if row is not None:
                    whose = (WHOSE_PLATFORM if platform_only or row["home"] == PLATFORM_HOME
                             else WHOSE_PERSON if row["scope"] == CredentialScope.PRINCIPAL.value
                             else WHOSE_ORGANIZATION)
                    variables[name] = MCPVariableDescription(name=name, is_set=True, whose=whose, kind=kind)
                elif name not in variables:
                    variables[name] = MCPVariableDescription(
                        name=name, is_set=False, reason=MISSING_NOT_SET_UP, kind=kind,
                        whose=WHOSE_PLATFORM if platform_only else WHOSE_ORGANIZATION)
        entry = person_entry(mcp_server_id, auth)
        if entry and env_var:
            # The person's entry is the only thing that fills its variable: there is no other key to fall back to.
            variables[env_var] = await self._describe_person_entry(mcp_server_id, entry, env_var, auth, context)
        return list(variables.values())

    def _readable_row(self, credential_key: str, context: CommandContext,
                      required_scopes: List[CredentialScope]) -> Optional[Dict[str, str]]:
        """``{"home", "scope"}`` of the row this caller would be given for ``credential_key``, or None; no value is read."""
        service = getattr(self.vault_client, "vault_service", None)
        if service is None or not hasattr(service, "readable_row"):
            raise RuntimeError("An MCP server's environment is described where the vault is held, not on a seat")
        found: Optional[Dict[str, str]] = service.readable_row(CredentialAccessRequest(
            principal_id=context.principal_id or "", tenant_id=context.tenant_id, credential_key=credential_key,
            required_scopes=required_scopes))
        return found

    @staticmethod
    async def _describe_person_entry(mcp_server_id: str, entry: str, env_var: str, auth: Dict[str, Any],
                                     context: CommandContext) -> MCPVariableDescription:
        """The variable a person's lockbox entry fills: set when the server could use it now, else why not."""
        from . import lockbox as lb
        from .lockbox_uses import mcp_consumer
        from .record_errors import RecordUnreadable

        lockbox = lb.get_lockbox()
        expected_kind = lb.KIND_SIGN_IN if str(auth.get("type") or "") == "oauth2" else lb.KIND_TOKEN
        state = await lockbox.state(entry, context.tenant_id, context.project_id, context.principal_id,
                                    mcp_consumer(mcp_server_id))
        about: Dict[str, Any] = {"name": env_var, "whose": WHOSE_PERSON, "entry": entry,
                                 "kind": state.kind or expected_kind, "scope": state.scope}
        if state.state == lb.STATE_NOT_A_PERSON:
            return MCPVariableDescription(is_set=False, reason=MISSING_NOT_A_PERSON, **about)
        if state.state == lb.STATE_NEEDS_CONNECTION:
            return MCPVariableDescription(is_set=False, reason=MISSING_NOT_CONNECTED, **about)
        if state.reason != lb.REASON_UNREADABLE:
            try:
                described = await lockbox.describe(entry, context.tenant_id, context.project_id, context.principal_id)
                about["last4"], about["account"] = described.last4, described.account
            except RecordUnreadable:
                logger.warning("mcp_environment_entry_unreadable", mcp_server_id=mcp_server_id, entry=entry,
                               tenant_id=context.tenant_id, principal_id=context.principal_id)
        if state.state == lb.STATE_CONNECTED:
            return MCPVariableDescription(is_set=True, **about)
        reason = MISSING_NOT_ALLOWED if state.state == lb.STATE_NEEDS_CONSENT else MISSING_NEEDS_RECONNECT
        return MCPVariableDescription(is_set=False, reason=reason, **about)

    def _map_credential_to_env_vars(
        self,
        credential_key: str,
        credential_data: Dict[str, Any],
        mcp_server_id: str,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, str]:
        """The environment one vault value gives a server, from its ``auth``.

        An OAuth client (``oauth:client_credentials:*``) gives
        ``{SERVER}_OAUTH_CLIENT_ID`` / ``_SECRET``; any other value gives
        ``auth.env_var`` from its ``auth.token_field`` (``access_token`` for
        ``oauth2``). An ``api_key`` value is read from ``auth.token_field``,
        then ``api_key``, ``key``, ``token`` and ``access_token``: the vault
        API stores a key as ``api_key``, the deploy's seed as
        ``access_token`` / ``token``. A value with none of them gives nothing
        and is logged.
        """
        env_vars: Dict[str, str] = {}
        auth_config = get_service_auth_config(mcp_server_id, tenant_id) or {}

        if credential_key.startswith("oauth:client_credentials:"):
            # The OAuth manager's client, for servers that run their own refresh.
            client_id_var, client_secret_var = oauth_client_env_names(mcp_server_id)
            if "client_id" in credential_data:
                env_vars[client_id_var] = credential_data["client_id"]
            if "client_secret" in credential_data:
                env_vars[client_secret_var] = credential_data["client_secret"]
            # The server's OAuth library talks to the loopback callback over HTTP.
            env_vars["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
            return env_vars

        env_var = auth_config.get("env_var")
        if auth_config.get("type") == "oauth2":
            token_field = auth_config.get("token_field") or "access_token"
            fields = [token_field]
        else:
            token_field = auth_config.get("token_field") or "token"
            fields = [token_field, "api_key", "key", "token", "access_token"]
        token_value = next((credential_data[f] for f in fields if credential_data.get(f)), None)
        if env_var and token_value:
            env_vars[env_var] = token_value
            logger.info("Setting credential as environment variable",
                        mcp_server_id=mcp_server_id, env_var=env_var, credential_key=credential_key)
        else:
            logger.warning("Credential gives the server no environment",
                           mcp_server_id=mcp_server_id, credential_key=credential_key,
                           env_var=env_var, token_field=token_field,
                           available_keys=list(credential_data.keys()))
        return env_vars

    def store_mcp_credential(
        self,
        mcp_server_id: str,
        credential_key: str,
        credential_data: Dict[str, Any],
        context: CommandContext,
        credential_type: Optional[CredentialType] = None,
        scope: Optional[CredentialScope] = None
    ) -> bool:
        """
        Store a credential for an MCP server in the vault.
        
        Args:
            mcp_server_id: ID of the MCP server
            credential_key: Key identifying the credential
            credential_data: The credential data to store
            context: Command execution context
            credential_type: Optional credential type
            scope: Optional access scope
            
        Returns:
            True if credential was stored successfully
        """
        try:
            # Get mapping to determine default values
            mapping = self.credential_mapping(mcp_server_id)
            
            if mapping:
                credential_type = credential_type or mapping.credential_types[0] if mapping.credential_types else CredentialType.CUSTOM
                scope = scope or mapping.required_scopes[0] if mapping.required_scopes else CredentialScope.PRINCIPAL
            else:
                credential_type = credential_type or CredentialType.CUSTOM
                scope = scope or CredentialScope.PRINCIPAL
            
            success =  self.vault_client.store_credential(
                credential_key=credential_key,
                credential_data=credential_data,
                context=context,
                credential_type=credential_type,
                scope=scope,
            )
            
            if success:
                logger.info("MCP credential stored successfully",
                           mcp_server_id=mcp_server_id,
                           credential_key=credential_key,
                           principal_id=context.principal_id)
            
            return success
            
        except Exception as e:
            logger.error("Failed to store MCP credential",
                        mcp_server_id=mcp_server_id,
                        credential_key=credential_key,
                        principal_id=context.principal_id,
                        error=str(e))
            return False
    
    def get_supported_mcp_servers(self) -> List[str]:
        """The platform's MCP servers whose ``auth`` names a credential, sorted."""
        from motet.core.bundles.mcp_installs import server_definitions

        return sorted(sid for sid, server in server_definitions().items()
                      if credential_mapping_for(sid, server.get("auth") if isinstance(server.get("auth"), dict) else None))
    
# Global integration instance
_vault_mcp_integration: Optional[VaultMCPIntegration] = None


def get_vault_mcp_integration() -> VaultMCPIntegration:
    """Get the global vault MCP integration instance."""
    global _vault_mcp_integration
    
    if _vault_mcp_integration is None:
        _vault_mcp_integration = VaultMCPIntegration()
    
    return _vault_mcp_integration


# Convenience functions for MCP tool integration
def get_mcp_credentials_from_vault(mcp_server_id: str, context: CommandContext, *,
                                   person_entry_read: bool = False) -> MCPCredentials:
    """The MCP server's vault environment and why each credential it did not get was not read; raises on a vault error.

    ``person_entry_read`` True leaves the calling user's token row out (the lockbox read it).
    """
    return get_vault_mcp_integration().mcp_credentials(mcp_server_id, context, person_entry_read=person_entry_read)


def get_mcp_env_vars_from_vault(
    mcp_server_id: str,
    context: CommandContext
) -> Dict[str, str]:
    """
    Convenience function to get MCP environment variables from vault.
    
    Args:
        mcp_server_id: ID of the MCP server
        context: Command execution context
        
    Returns:
        Dictionary of environment variables

    Raises:
        VaultUnavailable: the vault could not be read
    """
    integration = get_vault_mcp_integration()
    return  integration.get_mcp_environment_variables(mcp_server_id, context)


def store_mcp_credential_in_vault(
    mcp_server_id: str,
    credential_key: str,
    credential_data: Dict[str, Any],
    context: CommandContext
) -> bool:
    """
    Convenience function to store MCP credential in vault.
    
    Args:
        mcp_server_id: ID of the MCP server
        credential_key: Key identifying the credential
        credential_data: The credential data to store
        context: Command execution context
        
    Returns:
        True if credential was stored successfully
    """
    integration = get_vault_mcp_integration()
    return  integration.store_mcp_credential(
        mcp_server_id, credential_key, credential_data, context
    )


# Service auth configuration for the OAuth prompt flow
def get_service_auth_config(service_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """An MCP server's ``auth``, or None: from ``tenant_id``'s installed version, else the platform's published one.

    A server the tenant installed answers from its installs projection
    (``{T}:mcp:installed``, which the tenant's seats may read): the
    version's own ``auth``, or for a remote server or a tenant's stdio
    server the one its compile gives (``remote_servers.remote_auth_config``,
    ``tenant_servers.tenant_auth_config``: the server's own key). Only a server the tenant
    has not installed (or no tenant) is read from the platform's
    definitions, which carry the platform's OAuth apps; a seat never reads
    them (``plane_router.resolves_tenants`` is false there) and answers None
    for such a server. A server with no ``auth`` (or none found) answers None.
    """
    from motet.core.bundles.mcp_installs import installed_mcp_services, server_definitions
    from motet.core.mcp.remote_servers import is_remote, remote_auth_config
    from motet.core.mcp.tenant_servers import is_tenant_stdio, tenant_auth_config

    auth_config: Any = None
    if tenant_id:
        try:
            entry = installed_mcp_services(tenant_id).get(service_id)
        except Exception as e:
            logger.warning("mcp_auth_config_unreadable", service_id=service_id, tenant_id=tenant_id,
                           source="installs", error=str(e))
            entry = None
        if entry is not None:
            server = dict(entry.get("config") or {})
            if is_remote(server):
                auth_config = remote_auth_config(service_id, server)
            elif is_tenant_stdio(server):
                auth_config = tenant_auth_config(service_id, server)
            else:
                auth_config = server.get("auth")
            return dict(auth_config) if isinstance(auth_config, dict) else None
    from motet.core.distributed.plane_router import resolves_tenants

    if not resolves_tenants():
        return None  # a seat: the platform's definitions are not its to read; its tenant's installs answered above
    try:
        auth_config = (server_definitions().get(service_id) or {}).get("auth")
    except Exception as e:
        logger.warning("mcp_auth_config_unreadable", service_id=service_id, tenant_id=tenant_id,
                       source="platform", error=str(e))
        return None
    return dict(auth_config) if isinstance(auth_config, dict) else None


# Add method to VaultMCPIntegration class (setattr avoids pyright unknown-attribute on class)
setattr(
    VaultMCPIntegration,
    "get_service_auth_config",
    staticmethod(get_service_auth_config),
)


# Export main classes and functions
__all__ = [
    'VaultMCPIntegration',
    'MCPCredentialMapping',
    'MCPCredentials',
    'credential_mapping_for',
    'person_entry',
    'person_entry_servers',
    'get_vault_mcp_integration',
    'get_mcp_credentials_from_vault',
    'get_mcp_env_vars_from_vault',
    'store_mcp_credential_in_vault',
    'get_service_auth_config',
]

