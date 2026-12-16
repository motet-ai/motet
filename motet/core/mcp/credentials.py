"""
Motet - MCP Server Credentials

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    The environment an MCP server starts with for one instance, credentials
    included, and the identity that environment's vault values are read as.
    A worker builds it before it sends its server's seat the ``spawn``
    (``motet.core.mcp.stream_link_client``). A per-user
    (``Visibility.USER``) instance reads as the calling person; a shared
    (tenant, project or global) instance reads as its scope with no
    principal, so a user's OAuth token or principal-scoped credential never
    reaches an instance other users call.

Dependencies:
    - motet.core.security.vault_mcp_integration: the server's vault values
    - motet.core.security.lockbox: a person's own entry
    - motet.core.mcp.proxy.child_env: the environment a server's process gets

Usage:
    from motet.core.mcp.credentials import credential_context, instance_environment

    ctx = credential_context(cfg.visibility, tenant_id="acme", principal_id="u1", project_id="default")
    env, expires_at = await instance_environment("github", cfg, ctx)

Notes:
    - ``credential_context`` is the one place that picks the vault identity
      for an instance: the caller for a per-user instance, the instance's
      tenant and project with no principal for a shared one.
    - ``required_credential_error`` is why an instance of a service whose
      ``auth`` names an ``env_var`` is not started: the credential is
      refused, unreadable or not connected. ``instance_environment`` raises
      it (``MCPCredentialUnavailable``), so the call fails at once.
    - A server that acts as each caller (``vault_mcp_integration.person_entry``:
      ``auth.from: person``, or an ``oauth2`` server's users' sign-in) gets
      that person's lockbox entry through ``use_person_entry``, the one
      read of it: ``Lockbox.use`` with consumer ``mcp:{service}``, which
      picks the project's own entry or the one for every project, refreshes
      a due sign-in within the calling user's call and grant, checks a
      token whose last check is older than a day, and writes the audit
      row. An entry that cannot be used fails with ``person_entry_error``,
      worded for the state: connect, allow or reconnect. There is no
      fallback to a key of the server's, the organization's or the
      operator's environment. A call that runs as a service principal (a
      bundle's ``run_as``) has no entry of its own: ``Lockbox.use`` answers
      for the organization's entry an admin shared with it.
    - A server installed to act as the organization
      (``vault_mcp_integration.organization_entry``: ``auth.from:
      organization``) is a shared instance and reads the organization's
      entry through ``use_organization_entry``: ``OrganizationLockbox.use``
      with consumer ``mcp:{service}``, naming the organization and the
      project and no person, which writes the audit row. It needs the use
      record a person admin's install writes in their project (an admin
      switches it in other projects). An entry that cannot be used fails
      with ``organization_entry_error``; nothing stands in for it. Such a
      server runs one instance per project.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

import structlog

from motet.core.mcp.protocol import Visibility

logger = structlog.get_logger(__name__)


class MCPCredentialUnavailable(RuntimeError):
    """An instance of a service that needs a credential was not started without it; the message says why."""

    # The lockbox state when one person's own entry is why (``person_entry_error``), else "".
    state: str = ""


def _has_value(raw: Any) -> bool:
    """Set to something other than nothing or an unresolved ``${VAR}``."""
    text = str(raw or "").strip()
    return bool(text) and not (text.startswith("${") and text.endswith("}"))


def required_credential_error(service_id: str, service_config: Any, env_vars: Any,
                              missing: Any) -> Optional[MCPCredentialUnavailable]:
    """Why an instance of ``service_id`` cannot start with ``env_vars``, or None when it can.

    A service whose ``auth`` names an ``env_var`` needs it set in the
    environment the server starts with (``env_vars``: ``mcp_child_env`` of
    the instance's): from the vault, a value in its configured ``env``, or
    an operator's passthrough. Without it the server would
    start and never answer, so the call fails with this error before a seat
    is started. ``missing`` is the vault
    lookup's account (``MCPCredentials.missing``): a refusal or a failure
    is quoted per key; when every key is simply absent the user is told to
    connect the service (or, for a shared instance, that it is not set up).
    """
    auth = getattr(service_config, "auth", None)
    env_var = getattr(auth, "env_var", None) if auth is not None else None
    if not env_var or _has_value((env_vars or {}).get(env_var)):
        return None
    name = getattr(auth, "display_name", None) or service_id
    per_user = getattr(service_config, "visibility", None) == Visibility.USER
    whose = "this user" if per_user else "this tenant"
    reasons = dict(missing or {})
    if any(reasons.values()):
        detail = "; ".join(f"{key}: {why or 'not found'}" for key, why in sorted(reasons.items()))
        return MCPCredentialUnavailable(f"{name} credentials could not be read for {whose} ({detail})")
    keys = sorted(reasons) or [getattr(auth, "vault_credential_key", None) or env_var]
    action = "connect it, then call again" if per_user else "it has not been set up"
    return MCPCredentialUnavailable(f"{name} is not connected for {whose}: {action} "
                                    f"(no {', '.join(keys)} in the vault)")


def credential_context(
    visibility: Visibility,
    *,
    tenant_id: Optional[str],
    principal_id: Optional[str],
    project_id: Optional[str],
    command_context: Optional[Any] = None,
) -> Any:
    """The identity an instance reads its vault credentials as.

    A per-user instance reads as its principal (the calling command's context
    when there is one). A shared instance serves every caller of its scope, so
    it reads as that scope with no principal: principal-scoped rows, OAuth
    tokens among them, cannot match, whoever's call started it.
    """
    from motet.core.commands.base import CommandContext

    if visibility == Visibility.USER:
        if command_context is not None:
            return command_context
        return CommandContext(task_id="credential_lookup", principal_id=principal_id or "",
                              tenant_id=tenant_id or "", project_id=project_id or "")
    return CommandContext(task_id="credential_lookup", principal_id="",
                          tenant_id=tenant_id or getattr(command_context, "tenant_id", "") or "",
                          project_id=project_id or getattr(command_context, "project_id", "") or "")


async def use_person_entry(service_id: str, entry: str, ctx: Any) -> Any:
    """The calling user's lockbox entry for ``service_id``: ``Lockbox.use`` as consumer ``mcp:{service_id}``.

    The one read of a person's entry for an MCP server. It answers the
    lockbox's ``EntryUse``: the value, or the state that says why there is
    none. A token whose last check is older than a day is checked first.
    """
    from motet.core.security.lockbox import CHECK_AFTER_SECONDS, get_lockbox
    from motet.core.security.lockbox_uses import mcp_consumer

    return await get_lockbox().use(
        entry, getattr(ctx, "tenant_id", None), getattr(ctx, "project_id", None), getattr(ctx, "principal_id", None),
        mcp_consumer(service_id), task_id=str(getattr(ctx, "task_id", "") or ""),
        conversation_id=str(getattr(ctx, "conversation_id", "") or ""),
        parent_command_id=str(getattr(ctx, "command_id", "") or ""), check_after_seconds=CHECK_AFTER_SECONDS)


async def use_organization_entry(service_id: str, entry: str, ctx: Any) -> Any:
    """The organization's lockbox entry for a server installed to act as the organization.

    ``OrganizationLockbox.use`` as consumer ``mcp:{service_id}``, naming the
    instance's organization and project and no person. A token whose last
    check is older than a day is checked first off a seat.
    """
    from motet.core.security.lockbox import CHECK_AFTER_SECONDS
    from motet.core.security.lockbox_org import get_organization_lockbox
    from motet.core.security.lockbox_uses import mcp_consumer

    return await get_organization_lockbox().use(
        entry, getattr(ctx, "tenant_id", None), getattr(ctx, "project_id", None), mcp_consumer(service_id),
        task_id=str(getattr(ctx, "task_id", "") or ""), conversation_id=str(getattr(ctx, "conversation_id", "") or ""),
        parent_command_id=str(getattr(ctx, "command_id", "") or ""), check_after_seconds=CHECK_AFTER_SECONDS)


def organization_entry_error(service_id: str, service_config: Any, used: Any) -> MCPCredentialUnavailable:
    """Why a server that acts as the organization was not started: its organization entry cannot be used."""
    from motet.core.security import lockbox

    auth = getattr(service_config, "auth", None)
    name = getattr(auth, "display_name", None) or service_id
    state, reason = getattr(used, "state", ""), getattr(used, "reason", "")
    if state == lockbox.STATE_NEEDS_CONSENT:
        message = (f"{name} acts as your organization, and no admin has switched on its use of the organization's "
                   f"account in this project: an admin does that in the organization's lockbox")
    elif state == lockbox.STATE_NEEDS_RECONNECT:
        message = (f"{name} acts as your organization, and the organization's token needs replacing "
                   f"({reason or 'it stopped working'}): an admin replaces it in the organization's lockbox")
    else:
        message = (f"{name} acts as your organization, and the organization has no token for it yet: an admin adds "
                   f"one in the organization's lockbox")
    error = MCPCredentialUnavailable(message)
    error.state = str(state or lockbox.STATE_NEEDS_CONNECTION)
    return error


async def instance_environment(service_id: str, service_config: Any, ctx: Any) -> "tuple[Dict[str, str], Optional[str]]":
    """A stdio server's environment for one instance, credentials included, and when its token expires.

    The server's ``env``, the caller's lockbox entry for a server that
    acts as each caller (and nothing in its place when it cannot be used),
    the server's other vault values, then the check that a credential the
    server needs is there. ``ctx`` is ``credential_context``'s. Raises
    ``MCPCredentialUnavailable``. A worker calls it to build the ``spawn``
    of a server's seat.
    """
    from motet.core.mcp.protocol import Visibility
    from motet.core.mcp.proxy.child_env import mcp_child_env
    from motet.core.security.vault_mcp_integration import (
        MCPCredentials,
        get_mcp_credentials_from_vault,
        organization_entry,
        person_entry,
    )

    env_vars: Dict[str, str] = dict(service_config.env or {})
    entry = person_entry(service_id, service_config.auth) if service_config.visibility == Visibility.USER else None
    entry_use = await use_person_entry(service_id, entry, ctx) if entry else None
    if entry_use is not None and not entry_use.ok:
        raise person_entry_error(service_id, service_config, entry_use)
    # One instance per project: the organization's entry and switch are a project's, never another's.
    shared_entry = organization_entry(service_config.auth) if service_config.visibility == Visibility.PROJECT else None
    if shared_entry:
        # A server installed to act as the organization: the organization's own entry, and nothing in its place.
        entry_use = await use_organization_entry(service_id, shared_entry, ctx)
        if not entry_use.ok:
            raise organization_entry_error(service_id, service_config, entry_use)
    try:
        credentials = await asyncio.to_thread(
            get_mcp_credentials_from_vault, service_id, ctx, person_entry_read=entry_use is not None)
    except Exception as e:
        logger.warning("mcp_vault_credentials_failed", service_id=service_id, error=str(e),
                       error_type=type(e).__name__, exc_info=True)
        credentials = MCPCredentials(missing={"vault": f"{type(e).__name__}: {e}"})
    expires_at: Optional[str] = credentials.oauth_expires_at
    if credentials.env:
        env_vars.update(credentials.env)
    if entry_use is not None and service_config.auth is not None and service_config.auth.env_var:
        # Set last: the person's own value, over a configured or passed-through one.
        env_vars[service_config.auth.env_var] = entry_use.value
        if entry_use.kind == "sign_in":
            expires_at = entry_use.expires_at
    unavailable = required_credential_error(service_id, service_config, mcp_child_env(env_vars), credentials.missing)
    if unavailable is not None:
        raise unavailable
    return env_vars, expires_at


def person_entry_error(service_id: str, service_config: Any, used: Any) -> MCPCredentialUnavailable:
    """Why an instance was not started for a person whose entry could not be used, worded for the state."""
    from motet.core.security import lockbox

    auth = getattr(service_config, "auth", None)
    name = getattr(auth, "display_name", None) or service_id
    state, reason = getattr(used, "state", ""), getattr(used, "reason", "")
    from motet.core.security.lockbox_org import REASON_NOT_DECLARED, REASON_NOT_SHARED

    if state == lockbox.STATE_NEEDS_CONSENT and reason in (REASON_NOT_SHARED, REASON_NOT_DECLARED):
        message = (f"{name} acts as whoever calls it, and this call runs as a service principal that no organization "
                   f"entry is shared with: an admin shares one in the organization's lockbox")
    elif state == lockbox.STATE_NEEDS_CONSENT:
        message = (f"{name} is connected for this user, but this tool is not allowed to use it in this project: "
                   f"allow it, then call again")
    elif state == lockbox.STATE_NEEDS_RECONNECT:
        message = f"{name} needs reconnecting for this user ({reason or 'it stopped working'}): reconnect it, then call again"
    elif state == lockbox.STATE_NOT_A_PERSON:
        message = (f"{name} acts as the person who calls it, and this call runs as no person "
                   f"({reason or 'no person'}): nothing was used")
    else:
        message = f"{name} is not connected for this user: connect it, then call again"
    error = MCPCredentialUnavailable(message)
    error.state = str(state or lockbox.STATE_NEEDS_CONNECTION)
    return error
