"""
Motet - Tenant MCP Server Administration

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    What a tenant admin does to add and look after the organization's own
    MCP servers, under ``/api/v1/mcp/tenant-servers``, of two kinds
    (``KIND_REMOTE``: reached by URL; ``KIND_IMAGE``: a stdio server run
    in its own seat from an image, or from a PyPI or npm package that
    publish builds into one, ``tenant_servers``): check a URL, list a
    server's tools for review, turn it on (publish an ``mcp`` bundle
    version with the reviewed tools and install it for the organization),
    set its key, and remove it. The API routes parse, authorize and call
    ``review_listing``, ``turn_on``, ``set_key`` and ``remove`` here, which
    hold every rule and run each Redis and vault call off the event loop;
    the deploy commands they run come from the caller (``Deployer``: the
    API runs them as the admin, as ``/api/v1/deploy`` does). ``uninstall``
    is the one way an MCP server is taken from an organization, its own
    or a gallery server's: refused while an installed package depends on
    it, then the Audit row, the undeploy, the views kept of its tools
    (``clear_tool_views``), the review's rules and the key.

    An image server is reviewed from a draft: a version with no tools
    (``image_server_definition`` without ``tools``) that publish copies (or builds, from a package),
    checks and lists in an MCP server seat of the organization's and never installs.
    Turn on publishes the reviewed version and deletes the drafts
    (``remove_drafts``); the listing shows each server's newest reviewed
    version, never a draft (``tenant_servers``). A draft an admin walks
    away from is deleted by the platform's hourly sweep once it is older
    than ``MOTET_MCP_DRAFT_MAX_AGE_HOURS`` (``sweep_drafts``).

    Check and Review list the server from the API's own process through
    the bridge's client and rules (``remote_bridge``: the URL rule, the
    pinned connect, no redirects, the size caps), with the key the admin
    typed, which is stored only once that listing succeeds. Turn on lists
    it again just before the publish and refuses when a reviewed tool is
    gone or its parameters changed shape (``tool_review.listing_mismatch``).

    An OAuth server is signed in to before it is reviewed. ``prepare_sign_in``
    finds its authorization server, chooses the client (``remote_oauth``),
    stores the organization's sign-in record (the client, in the vault) and
    writes the sign-in as the organization's Lockbox definition
    (``lockbox_services.remote_entry_id``: ``org_`` and the server's id; its
    revision raised when its addresses or scopes change); a definition that
    cannot be written puts the record it replaced back (or removes the new
    one), so a new client is never sent to the old definition's addresses;
    the admin then
    connects their own account through the OAuth routes, and Review and
    Turn on list the server with the admin's own token. The server then
    runs one instance per user, each with that user's sign-in, which its
    compiled ``auth`` names as its entry.

    Review sets each turned-on tool's rule: none (its calls run) unless the
    admin makes it wait for approval (``Effect.APPROVE`` on
    ``mcp.<server>.<tool>``). Those rules are
    ordinary tool-policy rules, marked with ``REVIEW_NOTE``, so the Tool
    policy page shows them and a later review changes only its own.

    After it is on, the server's seat holds every listing to the review and
    the worker that starts it keeps a change report per version (``tool_changes``: new,
    removed, schema changed, description changed). A server's entry
    carries its report, a review listing marks each tool's change
    (``review_changes``), and the next Turn on publishes a new version and
    drops the report (``clear_tool_changes``). A review may also say that
    the organization trusts the server to change its tools while it runs
    (``set_trust_changes``, for its own server or a gallery one): what the
    running server lists is then offered without a review, except the
    tools the review turned off. Changing it restarts nothing: each
    worker's next call hands the running server's seat the new review, and
    the platform writes the server's tool-search entries again
    (``sync_tool_search``). A Turn on that changes how
    the server signs in deletes what the old way left, once the new version
    is published (``drop_old_sign_in``): the key, or the sign-in record and
    every member's token. A sign-in goes the way every service the
    organization defined goes (``lockbox.remove_service``): its definition,
    then each member's sign-in (revoked first, with the revocation taken
    while the definition was there), then every use record of its entry.

Dependencies:
    - motet.core.mcp.remote_bridge: the client, its listing, its URL rule and the private-address setting
    - motet.core.mcp.mcp_bundle: the version's manifest and server.yaml
    - motet.core.mcp.remote_servers and tenant_servers: the two kinds' server.yaml shapes
    - motet.core.bundles.bundle_registry: the tenant's published versions and installs
    - motet.core.oversight.tool_policy: the review's rules
    - motet.core.audit.events: the audit rows, written first
    - motet.core.mcp.remote_oauth: an OAuth server's discovery, client and token endpoints
    - motet.core.security.oauth_manager: the admin's and members' tokens
    - motet.core.mcp.tool_lists: the change reports kept per version
    - motet.core.bundles.deploy_models and dependencies: the publish, install and undeploy data; dependents

Usage:
    from motet.core.mcp import tenant_server_admin as admin

    found = await admin.turn_on(deployer, vault, "acme", "linear", admin.ServerChoice(url=..., auth="key", key=...,
                                tools=reviewed), actor="acme-admin", project_id=None)
    removed = await admin.remove(deployer, vault, "acme", "linear", actor="acme-admin")
    admin.tenant_server("acme", "linear")   # one server, read on its own
    admin.size_choice("acme")   # {"size_classes": ["small", "medium", "large"], "plan_max_size_class": "large"}
    tools = await admin.list_server_tools("linear", "https://mcp.linear.app/mcp", auth="key", key="lin_...")
    files = admin.bundle_files("linear", admin.server_definition(url=..., auth="key", ...), version="1.0.0")
    admin.apply_review_rules("acme", "linear", reviewed, actor="acme-admin")
    admin.sweep_drafts()   # {"status": "ok", "removed": [{"tenant_id", "server_id", "version", ...}], ...}

Notes:
    - A sign-in is the server's own definition ``org_<server>``: setting one
      up is refused (409) before anything is stored when the organization's
      token service of that id holds it (``sign_in_entry_taken``), and
      removing it removes only a definition that names the server, with
      every use record of its entry.
    - An organization has at most ``MOTET_MCP_TENANT_SERVERS_MAX`` of its own
      servers (20).
    - An image server's seat class is held to the organization's plan
      (``seat_settings.own_mcp_server_problem``): Review and Turn on refuse
      a class above its largest, except the class the installed version
      already runs in. Each listed server carries the classes it may
      choose (``size_classes``) and the plan's largest
      (``plan_max_size_class``); ``size_choice`` answers both for a server
      not added yet.
    - ``sweep_drafts`` (``imf.mcp.drafts.sweep``, hourly on the platform
      worker) deletes drafts older than ``MOTET_MCP_DRAFT_MAX_AGE_HOURS``
      (24) that no install names, with their package bytes. It reads the
      bundle record, skips a tenant whose Valkey sleeps, and keeps the
      pinned image, its host disks and the image index entry: a reviewed
      version of the same source runs that digest and reuses that entry.
    - Every edit is a new version (``next_version``: the patch number up by
      one); the organization's servers are its remote ``mcp`` packages, the
      newest version of each (``tenant_servers``; one of them read on its
      own, ``tenant_server``; how many, ``server_count``).
    - Removing an OAuth server deletes every member's token (each revoked
      at the provider when its metadata names a revocation endpoint), then
      its definition, then its sign-in record: the definition is made with
      the server and dies with it.
    - ``read_key`` answers "" only when no key is stored: a stored key it
      cannot use (refused, expired, a row without a key) is a 422 naming
      why, so a listing never says "listed with its key" over it.
    - Storing or deleting a key ends the server's running seats
      (``server_control.end_seats``), so no seat keeps the old key, and
      announces ``mcp.auth_updated`` / ``mcp.auth_revoked`` for the server.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Protocol, Tuple
import uuid

import structlog

from motet.core.utils.env import env_int

logger = structlog.get_logger(__name__)

# The two kinds of server an organization adds: reached by URL, or run from an image in its seat.
KIND_REMOTE = "remote"
KIND_IMAGE = "image"
ENV_MAX_SERVERS = "MOTET_MCP_TENANT_SERVERS_MAX"
DEFAULT_MAX_SERVERS = 20
ENV_DRAFT_MAX_AGE_HOURS = "MOTET_MCP_DRAFT_MAX_AGE_HOURS"
DEFAULT_DRAFT_MAX_AGE_HOURS = 24
REVIEW_NOTE = "Set when its remote MCP server's tools were reviewed"

AUDIT_ADDED = "mcp_server.added"
AUDIT_REVIEWED = "mcp_server.tools_reviewed"
AUDIT_KEY_SET = "mcp_server.key_set"
AUDIT_SIGN_IN_SET = "mcp_server.sign_in_set"
AUDIT_REMOVED = "mcp_server.removed"
AUDIT_TRUST_SET = "mcp_server.trust_changes_set"
AUDIT_QUESTIONS_SET = "mcp_server.questions_set"


class TenantServerError(Exception):
    """A request about a remote server the API answers with ``status`` and the reason."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class ProbeResult:
    """What an unauthenticated look at a URL found: the sign-in it asks for, and its tools when it asks none."""

    auth: str
    tools: List[Dict[str, Any]]
    # An OAuth server's authorization server, scopes and the client a sign-in would use.
    oauth: Optional[Dict[str, Any]] = None


def max_servers() -> int:
    return max(0, env_int(ENV_MAX_SERVERS, DEFAULT_MAX_SERVERS))


def listed_entry(tool: Dict[str, Any]) -> Dict[str, Any]:
    """A listed tool as review shows it: the server's text and why it cannot be offered."""
    from motet.core.mcp.remote_bridge import tool_fit_problem

    entry: Dict[str, Any] = {k: tool[k] for k in ("name", "title", "description", "inputSchema", "annotations")
                             if k in tool}
    entry["unfit"] = tool_fit_problem(tool)
    return entry


async def _listing(server_id: str, url: str, *, credential: str = "", key_header: str = "") -> List[Dict[str, Any]]:
    """The server's tools through the bridge's client and rules; raises what the client raises."""
    from motet.core.mcp.remote_bridge import RemoteBridge, RemoteMCPClient, allow_private, remote_url_refusal
    from motet.core.security.endpoint_urls import pinned_session

    refusal = remote_url_refusal(url)
    if refusal:
        raise TenantServerError(f"The URL is refused: {refusal}")
    client = RemoteMCPClient(url, session=pinned_session(allow_private=allow_private()), credential=credential,
                             key_header=key_header, service_id=server_id)
    try:
        return await RemoteBridge(client).list_tools()
    finally:
        await client.close()


def _cannot_list(exc: BaseException) -> TenantServerError:
    from motet.core.mcp.remote_bridge import BridgeError, failure_reason

    message = exc.message if isinstance(exc, BridgeError) else failure_reason(exc)
    return TenantServerError(f"The server could not be listed: {message}", status=422)


async def list_server_tools(server_id: str, url: str, *, auth: str, key: str = "",
                            key_header: str = "") -> List[Dict[str, Any]]:
    """Every tool the server lists, for review; ``TenantServerError`` with the reason when it cannot be listed.

    ``key`` is the server's key, or for an OAuth server the admin's own access token.
    """
    if auth == "key" and not key:
        raise TenantServerError("A key server is listed with its key")
    if auth == "oauth" and not key:
        raise TenantServerError("An OAuth server is listed with your own sign-in")
    try:
        tools = await _listing(server_id, url, credential=key if auth in ("key", "oauth") else "",
                               key_header=key_header if auth == "key" else "")
    except TenantServerError:
        raise
    except Exception as exc:
        raise _cannot_list(exc) from exc
    if not tools:
        raise TenantServerError("The server lists no tools")
    return [listed_entry(t) for t in tools]


def _sign_in_summary(found: Any, client_method: str) -> Dict[str, Any]:
    return {"issuer": found.issuer, "scopes": list(found.scopes), "client": client_method,
            "revocation": bool(found.revocation_endpoint)}


def sign_in_entry(server_id: str) -> str:
    """The Lockbox entry of an OAuth server's sign-in: the organization's definition ``org_<server>``."""
    from motet.core.security.lockbox_services import remote_entry_id

    return remote_entry_id(server_id)


def _registry() -> Any:
    from motet.core.tenancy.tenant_registry import TenantRegistry

    return TenantRegistry()


def write_sign_in_definition(tenant_id: str, server_id: str, record: Dict[str, Any], *, actor: str) -> Any:
    """Write the server's sign-in as the organization's definition, from its sign-in record; the stored record."""
    from motet.core.security.lockbox_services import remote_definition

    return _registry().set_service_definition(tenant_id, sign_in_entry(server_id),
                                              remote_definition(server_id, record), mcp_server=server_id,
                                              updated_by=actor)


def sign_in_entry_taken(tenant_id: str, server_id: str) -> str:
    """Why the server's sign-in entry (``org_<server>``) cannot be its definition: the organization's token service
    of that id holds it. "" when it is free or already this server's."""
    record = _registry().service_records(tenant_id).get(sign_in_entry(server_id))
    if record is None or record.definition is None or record.mcp_server == server_id:
        return ""
    return (f"{sign_in_entry(server_id)} is a token service your organization added; give the server another id, or "
            "remove that service first")


async def _listing_or_challenge(server_id: str, url: str) -> Tuple[Optional[List[Any]], str]:
    """List the server without signing in: (its tools, "") when it answers, (None, its ``WWW-Authenticate``
    challenge) when it answers ``401`` or ``403``; ``TenantServerError`` for anything else."""
    import aiohttp

    try:
        return await _listing(server_id, url), ""
    except TenantServerError:
        raise
    except aiohttp.ClientResponseError as exc:
        if exc.status not in (401, 403):
            raise _cannot_list(exc) from exc
        return None, str(exc.headers.get("WWW-Authenticate") or "") if exc.headers else ""
    except Exception as exc:
        raise _cannot_list(exc) from exc


async def probe(url: str, *, base_url: str = "") -> ProbeResult:
    """Look at a URL without signing in: ``none`` (and its tools), ``key``, or ``oauth`` (and where it signs in).

    A ``401`` or ``403`` is OAuth when the server's protected-resource
    metadata (named in its challenge, or at the well-known URLs) leads to
    an authorization server that takes PKCE; otherwise a key.
    """
    from motet.core.mcp import remote_oauth

    tools, challenge = await _listing_or_challenge("probe", url)
    if tools is not None:
        return ProbeResult(auth="none", tools=[listed_entry(t) for t in tools])
    try:
        found = await remote_oauth.discover(url, challenge)
    except remote_oauth.SignInError as sign_in:
        if "resource_metadata" in challenge:
            raise TenantServerError(f"The server asks for OAuth, but its sign-in cannot be used: {sign_in}")
        return ProbeResult(auth="key", tools=[])
    except Exception as other:
        raise _cannot_list(other) from other
    return ProbeResult(auth="oauth", tools=[],
                       oauth=_sign_in_summary(found, remote_oauth.client_method(found, base_url)))


async def prepare_sign_in(vault: Any, tenant_id: str, server_id: str, url: str, *, base_url: str, actor: str,
                          manual_client: Optional[Dict[str, Any]] = None,
                          scopes: Optional[List[str]] = None) -> Dict[str, Any]:
    """Find an OAuth server's sign-in, choose its client and store the organization's record (Audit row first).

    The client is the one the admin enters (``manual_client``: ``client_id``,
    ``client_secret``, ``token_endpoint_auth_method``), else the stack's
    metadata document, else one registered with the authorization server.
    """
    from motet.core.mcp import remote_oauth
    from motet.core.mcp.remote_bridge import remote_url_refusal
    from motet.core.mcp.remote_servers import client_credential_id
    from motet.core.security.vault_service import CredentialScope, CredentialType

    refusal = remote_url_refusal(url)
    if refusal:
        raise TenantServerError(f"The URL is refused: {refusal}")
    taken = await asyncio.to_thread(sign_in_entry_taken, tenant_id, server_id)
    if taken:
        # Refused before anything is stored: no sign-in record is left behind for an id another service holds.
        raise TenantServerError(taken, status=409)
    tools, challenge = await _listing_or_challenge(server_id, url)
    if tools is not None:
        raise TenantServerError("The server answers without signing in; add it with no sign-in")
    try:
        found = await remote_oauth.discover(url, challenge)
        manual = None
        if manual_client and str(manual_client.get("client_id") or "").strip():
            manual = remote_oauth.manual_client(str(manual_client["client_id"]),
                                                str(manual_client.get("client_secret") or ""),
                                                str(manual_client.get("token_endpoint_auth_method") or ""))
        client = await remote_oauth.choose_client(found, base_url, manual=manual)
    except remote_oauth.ManualClientNeeded as exc:
        raise TenantServerError(str(exc), status=409) from exc
    except remote_oauth.SignInError as exc:
        raise TenantServerError(f"The server's sign-in cannot be used: {exc}") from exc
    except TenantServerError:
        raise
    except Exception as exc:
        raise _cannot_list(exc) from exc
    record = remote_oauth.sign_in_record(found, client, base_url=base_url, scopes=scopes)
    # The record the server signs in with now, so a definition that cannot be written leaves the pair as it was.
    previous = await asyncio.to_thread(_stored_sign_in_record, vault, tenant_id, server_id, actor)
    await asyncio.to_thread(audit, AUDIT_SIGN_IN_SET, tenant_id, server_id, actor,
                            f"signs in at {found.issuer} with a {client['method'].replace('_', ' ')} client")
    stored = await asyncio.to_thread(
        vault.store_credential, credential_id=client_credential_id(server_id), credential_data=record,
        credential_type=CredentialType.OAUTH_TOKEN, scope=CredentialScope.TENANT,
        principal_id=actor, tenant_id=tenant_id,
        description=f"Sign-in for the remote MCP server {server_id}")
    if not stored:
        raise TenantServerError(f"The sign-in for {server_id} could not be stored", status=500)
    try:
        await asyncio.to_thread(write_sign_in_definition, tenant_id, server_id, record, actor=actor)
    except Exception as exc:
        logger.error("tenant_server_sign_in_definition_failed", tenant_id=tenant_id, server_id=server_id,
                     error=str(exc)[:300], error_type=type(exc).__name__, exc_info=True)
        # The sign-in goes to the definition's addresses with the record's client: put the record back, so a new
        # client is never sent to the old definition's addresses.
        await asyncio.to_thread(_restore_sign_in_record, vault, tenant_id, server_id, previous, actor)
        raise TenantServerError(f"The sign-in for {server_id} could not be stored: {exc}", status=500) from exc
    return {**_sign_in_summary(found, client["method"]), "scopes": list(record["scopes"]),
            "entry": sign_in_entry(server_id)}


def _stored_sign_in_record(vault: Any, tenant_id: str, server_id: str, actor: str) -> Optional[Dict[str, Any]]:
    """The server's sign-in record as stored now, or None when there is none. A record that is there and cannot be
    read refuses the change (``TenantServerError``): without it a failed change could not be undone."""
    from motet.core.mcp.remote_servers import client_credential_id
    from motet.core.security.vault_service import CredentialAccessRequest

    credential_id = client_credential_id(server_id)
    found = vault.retrieve_credential(CredentialAccessRequest(
        principal_id=actor, tenant_id=tenant_id, credential_key=credential_id))
    if found.success and found.credential_data:
        return dict(found.credential_data)
    if vault.credential_exists(credential_id, tenant_id):
        logger.warning("tenant_server_sign_in_record_unreadable", tenant_id=tenant_id, server_id=server_id,
                       reason=str(found.error_message or "")[:200])
        raise TenantServerError(f"The stored sign-in for {server_id} cannot be read, so it is not changed",
                                status=500)
    return None


def _restore_sign_in_record(vault: Any, tenant_id: str, server_id: str, previous: Optional[Dict[str, Any]],
                            actor: str) -> None:
    """Put back the record a change replaced (``previous``), or remove the new one when there was none. A failure is
    logged at error: the record and the definition then disagree until the sign-in is set up again."""
    from motet.core.mcp.remote_servers import client_credential_id
    from motet.core.security.vault_service import CredentialScope, CredentialType

    credential_id = client_credential_id(server_id)
    try:
        if previous is None:
            vault.delete_credential(credential_id, actor, tenant_id)
        elif not vault.store_credential(
                credential_id=credential_id, credential_data=previous, credential_type=CredentialType.OAUTH_TOKEN,
                scope=CredentialScope.TENANT, principal_id=actor,
                tenant_id=tenant_id, description=f"Sign-in for the remote MCP server {server_id}"):
            raise RuntimeError("the vault did not store it")
        logger.info("tenant_server_sign_in_record_restored", tenant_id=tenant_id, server_id=server_id,
                    removed=previous is None)
    except Exception as exc:
        logger.error("tenant_server_sign_in_record_not_restored", tenant_id=tenant_id, server_id=server_id,
                     error=str(exc)[:300], error_type=type(exc).__name__, exc_info=True)


async def admin_token(tenant_id: str, server_id: str, *, principal_id: str, project_id: Optional[str]) -> str:
    """The admin's own access token for an OAuth server (refreshed when due); ``TenantServerError`` without one.

    Their lockbox entry, used by the server it is for (``Lockbox.use`` as
    ``mcp:{server}``): the project's own sign-in or the one for every project.
    """
    from motet.core.security import lockbox
    from motet.core.security.lockbox_uses import mcp_consumer

    used = await lockbox.get_lockbox().use(sign_in_entry(server_id), tenant_id, project_id, principal_id,
                                           mcp_consumer(server_id))
    if used.ok:
        return str(used.value)
    if used.state == lockbox.STATE_NEEDS_RECONNECT:
        raise TenantServerError(f"Your sign-in to the server stopped working ({used.reason}); connect again")
    if used.state == lockbox.STATE_NEEDS_CONSENT:
        raise TenantServerError("Allow the server to use your sign-in in this project first (your lockbox)")
    raise TenantServerError("Connect your own account to the server first: its tools are listed with your sign-in")


def _member_tokens(vault: Any, tenant_id: str, server_id: str) -> List[Tuple[str, str]]:
    """Every member's token row for an OAuth server's sign-in (its entry), as (project, principal)."""
    from motet.core.security.oauth_manager import oauth_tokens_tenant_prefix

    prefix = oauth_tokens_tenant_prefix(sign_in_entry(server_id), tenant_id)
    out: List[Tuple[str, str]] = []
    for _home, credential_id in vault.record.list_ids([tenant_id]):
        if credential_id.startswith(prefix):
            project_id, _, principal_id = credential_id[len(prefix):].partition(":")
            if principal_id:
                out.append((project_id, principal_id))
    return out


def connected_people(vault: Any, tenant_id: str, server_id: str) -> int:
    """How many people have connected their own account to an OAuth server (a count, no names)."""
    return len({principal for _project, principal in _member_tokens(vault, tenant_id, server_id)})


async def remove_sign_in(vault: Any, tenant_id: str, server_id: str, *, actor: str) -> Dict[str, int]:
    """Delete an OAuth server's sign-in: ``lockbox.remove_service`` (its definition, then every member's sign-in,
    each revoked at the provider first, then every use record of its entry), then its sign-in record, which the
    revocations need.

    The revocation is taken before the definition goes
    (``OAuthManager.removal_revoker``). Only the server's own definition is
    touched: when the organization's token service of the same id holds the
    entry (a sign-in record left by an earlier setup), its definition, its
    members' entries and their uses are that service's and stay; only the
    sign-in record goes. The caller has written the Audit row.
    """
    from motet.core.mcp.remote_servers import client_credential_id
    from motet.core.security.lockbox import LockboxError, remove_service
    from motet.core.security.lockbox_templates import KIND_SIGN_IN
    from motet.core.security.oauth_manager import get_oauth_manager

    entry = sign_in_entry(server_id)
    deleted = revoked = 0
    if await asyncio.to_thread(sign_in_entry_taken, tenant_id, server_id):
        logger.warning("tenant_server_sign_in_entry_held_by_token_service", tenant_id=tenant_id, server_id=server_id,
                       entry=entry)
    else:
        try:
            revoker = await get_oauth_manager().removal_revoker(entry, tenant_id)
        except Exception as exc:
            # The sign-ins are still deleted; only the provider is not asked to forget them.
            logger.warning("tenant_server_sign_in_revoker_unavailable", tenant_id=tenant_id, server_id=server_id,
                           error=str(exc), error_type=type(exc).__name__)
            revoker = None
        try:
            removed = await remove_service(
                tenant_id, entry, vault_service=vault, kinds=(KIND_SIGN_IN,), revoke=revoker,
                remove_definition=lambda: _registry().remove_service_definition(tenant_id, entry,
                                                                                mcp_server=server_id))
        except LockboxError as exc:
            # Every step ran; some did not finish. The sign-in record still goes, and the admin is told.
            await asyncio.to_thread(vault.delete_credential, client_credential_id(server_id), actor, tenant_id)
            raise TenantServerError(str(exc), status=500) from exc
        deleted, revoked = removed["entries"], removed["revoked"]
    await asyncio.to_thread(vault.delete_credential, client_credential_id(server_id), actor, tenant_id)
    return {"tokens_deleted": deleted, "tokens_revoked": revoked}


async def drop_old_sign_in(vault: Any, tenant_id: str, server_id: str, *, was: str, now: str,
                           actor: str) -> None:
    """Delete what the server's old way of signing in left once a version signs in another way.

    A key server's key, or an OAuth server's sign-in and every member's token (revoked at the provider when it
    can); nothing when the way is the same.
    """
    if was == now:
        return
    if was == "key":
        await asyncio.to_thread(delete_key, vault, tenant_id, server_id, actor=actor)
    elif was == "oauth":
        await remove_sign_in(vault, tenant_id, server_id, actor=actor)


def server_definition(*, url: str, auth: str, visibility: str, tools: List[Dict[str, Any]],
                      key_header: str = "", oauth: Optional[Dict[str, Any]] = None,
                      lifetime: str = "idle_timeout") -> Dict[str, Any]:
    """A remote server's ``server.yaml`` from what the admin chose; an OAuth server names where it signs in."""
    remote: Dict[str, Any] = {"url": url, "auth": auth}
    if key_header:
        remote["key_header"] = key_header
    if oauth:
        remote["oauth"] = {"authorization_server": str(oauth.get("issuer") or ""),
                           "scopes": list(oauth.get("scopes") or []),
                           "client": str((oauth.get("client") or {}).get("method") or "")}
    return {"transport": "remote", "remote": remote, "visibility": visibility, "lifecycle_duration": lifetime,
            "tools": tools}


def image_server_definition(*, ref: str = "", command: str = "", args: List[str], env: Dict[str, str],
                            key_env: str, visibility: str, size_class: str,
                            tools: Optional[List[Dict[str, Any]]] = None, signed_by: Optional[Dict[str, str]] = None,
                            lifetime: str = "idle_timeout",
                            package: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """A tenant's stdio server's ``server.yaml`` from what the admin chose; no ``tools`` is a draft for review.

    It runs an image by digest (``ref`` and its ``command``) or a PyPI or npm ``package`` (``registry``,
    ``name``, ``version`` and optionally ``bin``), whose command publish sets.
    """
    source: Dict[str, Any]
    if package:
        source = {"kind": package["registry"], "package": package["name"], "version": package["version"]}
        if package.get("bin"):
            source["bin"] = package["bin"]
    else:
        source = {"kind": "image", "ref": ref}
        if signed_by:
            source["signed_by"] = dict(signed_by)
    server: Dict[str, Any] = {"transport": "stdio", "source": source, "args": list(args),
                              "visibility": visibility, "lifecycle_duration": lifetime,
                              "x-seat": {"size_class": size_class}}
    if not package:
        server["command"] = command
    if env:
        server["env"] = dict(env)
    if key_env:
        server["auth"] = {"type": "api_key", "env_var": key_env}
    if tools is not None:
        server["tools"] = tools
    return server


def image_block(server: Dict[str, Any]) -> Dict[str, Any]:
    """An image server's ``server.yaml`` as the admin chose it: the inverse of ``image_server_definition``.

    A package server's ``package`` is its registry, name, version and executable, and ``command`` the one
    publish set."""
    from motet.core.mcp.tenant_servers import is_package_source, source_block, source_image

    raw_auth, raw_seat = server.get("auth"), server.get("x-seat")
    auth: Dict[str, Any] = raw_auth if isinstance(raw_auth, dict) else {}
    seat: Dict[str, Any] = raw_seat if isinstance(raw_seat, dict) else {}
    source = source_block(server)
    package = {"registry": str(source.get("kind")), "name": str(source.get("package") or ""),
               "version": str(source.get("version") or ""),
               "bin": str(source.get("bin") or "")} if is_package_source(server) else None
    return {"ref": source_image(server), "signed_by": source.get("signed_by"), "package": package,
            "command": str(server.get("command") or ""), "args": list(server.get("args") or []),
            "env": dict(server.get("env") or {}), "key_env": str(auth.get("env_var") or ""),
            "size_class": str(seat.get("size_class") or "small")}


def bundle_files(server_id: str, server: Dict[str, Any], *, version: str, description: str = "") -> Dict[str, bytes]:
    """The tenant's server as an ``mcp`` bundle: a manifest in the server's own namespace and its ``server.yaml``."""
    from motet.core.mcp.mcp_bundle import mcp_bundle_files
    from motet.core.mcp.package_build import package_label
    from motet.core.mcp.tenant_servers import is_package_source, source_block, source_image

    shown = (str((server.get("remote") or {}).get("url") or "") or source_image(server)
             or (package_label(source_block(server)) if is_package_source(server) else ""))
    return mcp_bundle_files(server_id, server, version=version, description=description or shown)


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client()


def next_version(tenant_id: str, server_id: str) -> str:
    """The manifest version an edit publishes: the newest one's patch number up by one, ``1.0.0`` for the first.

    Registry versions are content hashes; the number is the newest package's ``manifest_version``.
    """
    from motet.core.bundles import bundle_registry as registry

    client = _redis()
    newest = registry.latest_version(client, tenant_id, server_id)
    record = registry.get_package(client, tenant_id, server_id, newest) if newest else None
    latest = record.manifest_version if record is not None else ""
    if not latest:
        return "1.0.0"
    parts = latest.split(".")
    try:
        return ".".join(parts[:-1] + [str(int(parts[-1]) + 1)])
    except ValueError:
        return f"{latest}.1"


def _versions(tenant_id: str, name: str) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """Each version of ``name`` in the organization's registry, newest first, with its catalog."""
    from motet.core.bundles import bundle_registry as registry

    client = _redis()
    for version in reversed(registry.list_versions(client, tenant_id, name)):
        record = registry.get_package(client, tenant_id, name, version)
        yield version, dict(record.catalog or {}) if record is not None else {}


def _is_image_draft(server: Dict[str, Any]) -> bool:
    """An image server's version published only to be listed for a review: it names a source and no tools.

    (``remote_servers.is_draft`` is any server.yaml without tools, as a remote one is before its review.)"""
    return server.get("tools") is None and bool(server.get("source"))


def _tenant_package(tenant_id: str, name: str) -> Optional[Dict[str, Any]]:
    """A tenant's own server's newest reviewed version (a draft for review is left out), or None."""
    from motet.core.mcp.remote_servers import is_remote
    from motet.core.mcp.tenant_servers import is_tenant_stdio
    from motet_sdk.bundle_types import TYPE_MCP, declared_type

    for version, catalog in _versions(tenant_id, name):
        server = dict(catalog.get("server") or {})
        if declared_type(catalog) != TYPE_MCP or not (is_remote(server) or is_tenant_stdio(server)):
            return None
        if not _is_image_draft(server):
            build = dict(catalog.get("server_build") or {})
            return {"version": version, "server": server, "signature": catalog.get("server_signature"),
                    "build": {k: build.get(k) for k in ("packages", "findings", "bin", "reused")} if build else None}
    return None


def remove_drafts(tenant_id: str, server_id: str) -> int:
    """Delete the server's draft versions (published for a review, never installed); how many it deleted."""
    from motet.core.bundles import bundle_registry as registry

    client = _redis()
    installed = {i.name: i.bundle_version for i in registry.list_installs(client, tenant_id)}
    deleted = 0
    for version, catalog in list(_versions(tenant_id, server_id)):
        if installed.get(server_id) != version and _is_image_draft(dict(catalog.get("server") or {})):
            deleted += int(bool(registry.delete_package(client, tenant_id, server_id, version)))
    return deleted


def draft_max_age_hours() -> int:
    """How long a draft is kept after its publish before ``sweep_drafts`` deletes it (at least one hour)."""
    return max(env_int(ENV_DRAFT_MAX_AGE_HOURS, DEFAULT_DRAFT_MAX_AGE_HOURS), 1)


def _is_tenant_draft(catalog: Dict[str, Any]) -> bool:
    """Whether a package version's catalog is a tenant's own stdio server's draft."""
    from motet.core.mcp.tenant_servers import is_tenant_stdio
    from motet_sdk.bundle_types import TYPE_MCP, declared_type

    server = dict(catalog.get("server") or {})
    return declared_type(catalog) == TYPE_MCP and is_tenant_stdio(server) and _is_image_draft(server)


def _stale_drafts(owner: str, cutoff: float) -> List[Tuple[str, str, float]]:
    """``owner``'s drafts published before ``cutoff`` and not installed: (server, version, published_at).

    Read from the bundle record, never the owner's Valkey; its installs only when it has an old draft.
    """
    from motet.core.bundles.bundle_record import get_bundle_record

    record = get_bundle_record()
    old = sorted((name, version, at) for (name, version), (row, at) in record.packages(owner).items()
                 if at < cutoff and _is_tenant_draft(dict(row.get("catalog") or {})))
    if not old:
        return []
    installs = record.snapshot(owner)[1].installs
    installed = {name: str(row.get("bundle_version") or "") for name, row in installs.items()}
    return [(name, version, at) for name, version, at in old if installed.get(name) != version]


def sweep_drafts(*, now: Optional[float] = None, max_age_hours: Optional[int] = None) -> Dict[str, Any]:
    """Delete every tenant's drafts older than ``MOTET_MCP_DRAFT_MAX_AGE_HOURS`` that no install names.

    A draft an admin walks away from is otherwise kept until that server's
    next Review, Turn on or Remove. Each version goes with its package
    bytes (``bundle_registry.delete_package``). A tenant whose Valkey
    sleeps is skipped, not woken; the first pass after its wake sweeps it.
    A tenant that fails is logged and the others are swept.
    """
    import time

    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.bundle_record import get_bundle_record
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.distributed.tenant_valkey_sleep import awake_only

    hours = max_age_hours if max_age_hours is not None else draft_max_age_hours()
    clock = time.time() if now is None else now
    cutoff = clock - hours * 3600.0
    owners = [o for o, _rev in get_bundle_record().revisions() if o != PLATFORM_TENANT_ID]
    removed: List[Dict[str, Any]] = []
    errors: Dict[str, str] = {}
    for owner in awake_only(owners):
        try:
            stale = _stale_drafts(owner, cutoff)
            if not stale:
                continue
            client = _redis()
            for name, version, at in stale:
                if registry.delete_package(client, owner, name, version):
                    removed.append({"tenant_id": owner, "server_id": name, "version": version, "published_at": at})
                    logger.info("mcp_draft_swept", tenant_id=owner, server_id=name, version=version,
                                age_hours=round((clock - at) / 3600.0, 1))
        except Exception as exc:
            errors[owner] = f"{type(exc).__name__}: {exc}"
            logger.warning("mcp_draft_sweep_tenant_failed", tenant_id=owner, error=str(exc),
                           error_type=type(exc).__name__, exc_info=True)
    if removed or errors:
        logger.info("mcp_draft_sweep_done", removed=len(removed), failed=len(errors), max_age_hours=hours)
    return {"status": "partial" if errors else "ok", "removed": removed, "errors": errors,
            "max_age_hours": hours}


def size_choice(tenant_id: str) -> Dict[str, Any]:
    """The seat classes the organization's own image servers may run in (``size_classes``, up to its plan's largest)
    and that largest (``plan_max_size_class``)."""
    from motet.core.bundles.seat_settings import mcp_size_choice

    return mcp_size_choice(tenant_id)


def _require_seat_class(tenant_id: str, server_id: str, image: Optional[Dict[str, Any]]) -> None:
    """Refuse (422) an image server's seat class above the organization's plan's largest; the class its installed
    version already runs in is kept."""
    from motet.core.bundles.seat_settings import own_mcp_server_problem

    size = str((image or {}).get("size_class") or "small")
    problem = own_mcp_server_problem(_redis(), tenant_id, server_id, size)
    if problem:
        raise TenantServerError(f"{server_id} cannot run in a {size} seat: {problem}")


def _server_entry(tenant_id: str, name: str, install: Any,
                  sizes: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """One of the organization's own servers as its listing shows it (None when ``name`` is not one), with its
    ``install`` (None when it is not installed) and the seat classes it may choose (``sizes``, ``size_choice``)."""
    from motet.core.mcp.remote_servers import is_remote, remote_block
    from motet.core.mcp.tenant_servers import own_scope

    found = _tenant_package(tenant_id, name)
    if found is None:
        return None
    installed_version = install.bundle_version if install is not None else None
    server, on = found["server"], installed_version == found["version"]
    entry: Dict[str, Any] = {
        "server_id": name, "version": found["version"],
        "visibility": str(server.get("visibility") or "project"),
        "lifecycle_duration": own_scope(server).lifetime,
        "tools": [dict(t) for t in server.get("tools") or [] if isinstance(t, dict)],
        "enabled": on, "changes": tool_changes(tenant_id, name, found["version"], server) if on else None,
        "trust_changes": bool(install is not None and install.trust_changes),
        "questions": not bool(install is not None and install.questions_off),
        **(sizes if sizes is not None else size_choice(tenant_id)),
    }
    if is_remote(server):
        remote = remote_block(server)
        entry.update(kind=KIND_REMOTE, url=str(remote.get("url") or ""), auth=str(remote.get("auth") or "none"),
                     key_header=str(remote.get("key_header") or ""),
                     sign_in=dict(remote["oauth"]) if isinstance(remote.get("oauth"), dict) else None)
    else:
        image = image_block(server)
        entry.update(kind=KIND_IMAGE, url="", auth="key" if image["key_env"] else "none", key_header="",
                     sign_in=None, image={**image, "signature": found.get("signature"), "build": found.get("build")})
    return entry


def tenant_servers(tenant_id: str) -> List[Dict[str, Any]]:
    """The organization's own servers, remote and image: each one's newest reviewed version, how it runs and signs
    in, its tools and whether it is on."""
    from motet.core.bundles import bundle_registry as registry

    client = _redis()
    installed = {i.name: i for i in registry.list_installs(client, tenant_id)}
    sizes = size_choice(tenant_id)
    entries = (_server_entry(tenant_id, name, installed.get(name), sizes)
               for name in sorted(registry.list_packages(client, tenant_id)))
    return [entry for entry in entries if entry is not None]


def _is_bundle_name(name: str) -> bool:
    """Whether ``name`` can name a package in the registry (a path parameter is not checked before it gets here)."""
    return bool(name) and name == name.strip() and ":" not in name


def tenant_server(tenant_id: str, server_id: str) -> Optional[Dict[str, Any]]:
    """One of the organization's own servers, read on its own (as ``tenant_servers`` lists it), or None."""
    from motet.core.bundles import bundle_registry as registry

    if not _is_bundle_name(server_id):
        return None
    return _server_entry(tenant_id, server_id, registry.get_install(_redis(), tenant_id, server_id))


def server_count(tenant_id: str) -> int:
    """How many servers of its own the organization has (``tenant_servers``'s length, without their state)."""
    from motet.core.bundles import bundle_registry as registry

    return sum(1 for name in registry.list_packages(_redis(), tenant_id) if _tenant_package(tenant_id, name))


def tool_changes(tenant_id: str, server_id: str, version: str,
                 server: Dict[str, Any]) -> Optional[Dict[str, List[str]]]:
    """What the server's listings changed against the review of ``version`` (names by kind), or None.

    The report is kept per tool-list version, which an image server's names its pinned image.
    """
    from motet.core.mcp.tool_lists import load_tool_changes_sync, service_version

    found = load_tool_changes_sync(server_id, service_version({**server, "bundle_version": version}),
                                   tenant_id=tenant_id)
    return {str(k): list(v) for k, v in found["changes"].items()} if found else None


def clear_tool_views(tenant_id: str, server_id: str) -> None:
    """Drop the organization's view of the server and every person's: the server is gone.

    A failure is logged and does not stop the removal: a view is for one version of the server, and the first
    listing after a later install writes or clears it.
    """
    from motet.core.mcp.start_failures import clear_failed_start
    from motet.core.mcp.tool_lists import clear_person_views_sync, clear_tool_view_sync

    clear_failed_start(tenant_id, server_id)
    try:
        clear_tool_view_sync(server_id, tenant_id=tenant_id)
        clear_person_views_sync(server_id, tenant_id=tenant_id)
    except Exception as exc:
        logger.warning("tenant_server_tool_views_not_cleared", tenant_id=tenant_id, server_id=server_id,
                       error=str(exc), error_type=type(exc).__name__, exc_info=True)


def clear_tool_changes(tenant_id: str, server_id: str) -> None:
    """Drop the server's change report: a new review replaced the version it was against, or the server is gone."""
    from motet.core.mcp.tool_lists import clear_tool_changes_sync

    clear_tool_changes_sync(server_id, tenant_id=tenant_id)


def review_changes(reviewed_tools: List[Dict[str, Any]], listed: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """What a review listing changed against the reviewed tools (``tool_review.Reviewed.changes``)."""
    from motet.core.mcp.tool_review import Reviewed

    return Reviewed.from_rows(reviewed_tools).changes(listed)


def version_count(tenant_id: str, server_id: str) -> int:
    """How many versions of the server the organization's registry holds."""
    from motet.core.bundles import bundle_registry as registry

    return len(registry.list_versions(_redis(), tenant_id, server_id))


def remove_versions(tenant_id: str, server_id: str) -> int:
    """Delete every version of the server left in the organization's registry; how many it deleted.

    The undeploy of a server no organization installs already deletes its versions, so this usually finds none.
    """
    from motet.core.bundles import bundle_registry as registry

    client = _redis()
    removed = 0
    for version in registry.list_versions(client, tenant_id, server_id):
        removed += int(registry.delete_package(client, tenant_id, server_id, version))
    return removed


def apply_review_rules(tenant_id: str, server_id: str, tools: List[Dict[str, Any]], *, actor: str) -> Dict[str, List[str]]:
    """Make the review's rules match the reviewed tools: ``approve`` on each offered tool whose rule says so.

    Only rules a review made (``REVIEW_NOTE``) are removed; an admin's own
    rules on the server's tools stay.
    """
    from motet.core.oversight.tool_policy import Effect, add_rule, remove_rule, tenant_rules

    wanted = {f"mcp.{server_id}.{t['name']}" for t in tools
              if str(t.get("state") or "offered") == "offered" and t.get("rule") == "approve"}
    prefix = f"mcp.{server_id}."
    existing = [r for r in tenant_rules(tenant_id, fresh=True) if r.tool.startswith(prefix) and r.note == REVIEW_NOTE]
    report: Dict[str, List[str]] = {"added": [], "removed": []}
    for rule in existing:
        if rule.tool not in wanted or rule.effect is not Effect.APPROVE or rule.project_id or rule.agent_id:
            remove_rule(tenant_id, rule.rule_id, actor=actor)
            report["removed"].append(rule.tool)
    kept = {r.tool for r in existing if r.tool in wanted and r.effect is Effect.APPROVE
            and not r.project_id and not r.agent_id}
    for tool in sorted(wanted - kept):
        add_rule(tenant_id, tool=tool, effect=Effect.APPROVE, actor=actor, note=REVIEW_NOTE)
        report["added"].append(tool)
    return report


def review_approvals(tenant_id: str, server_id: str) -> List[str]:
    """The server's tools whose calls wait for approval by its review's rule (the rules ``apply_review_rules`` made)."""
    from motet.core.oversight.tool_policy import Effect, tenant_rules

    prefix = f"mcp.{server_id}."
    return sorted(r.tool[len(prefix):] for r in tenant_rules(tenant_id) if r.tool.startswith(prefix)
                  and r.note == REVIEW_NOTE and r.effect is Effect.APPROVE and not r.project_id and not r.agent_id)


def remove_review_rules(tenant_id: str, server_id: str, *, actor: str) -> List[str]:
    """Remove the rules the server's reviews made."""
    return apply_review_rules(tenant_id, server_id, [], actor=actor)["removed"]


def audit(command_type: str, tenant_id: str, server_id: str, actor: str, detail: str) -> None:
    """One Audit row for a change to a remote server, written strictly first (raises when it cannot be)."""
    from motet.core.audit.events import record_api_action

    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": command_type, "task_id": f"mcp_server:{tenant_id}:{server_id}",
        "tenant_id": tenant_id, "principal_id": actor, "project_id": None,
        "detail": f"{server_id}: {detail}"[:500],
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }, strict=True)


def _set_install_choice(tenant_id: str, server_id: str, *, field: str, value: bool, audit_type: str, detail: str,
                        actor: str, after_write: Optional[Callable[[], None]] = None) -> bool:
    """Set one yes-or-no choice on the organization's install of ``server_id`` (``field``, written by the
    registry's ``set_<field>``); True when that changed anything.

    The Audit row is written first (who turned it on or off), then the install, then ``after_write``, then the
    organization's installed servers are rewritten and its running workers told. 404 for a server the
    organization does not run.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles import mcp_installs

    client = _redis()
    install = registry.get_install(client, tenant_id, server_id)
    if install is None:
        raise TenantServerError(f"The organization does not run {server_id!r}", status=404)
    if bool(getattr(install, field)) == bool(value):
        return False
    audit(audit_type, tenant_id, server_id, actor, detail)
    getattr(registry, f"set_{field}")(client, tenant_id, server_id, bool(value))
    if after_write is not None:
        after_write()
    changed, removed = mcp_installs.installed_changes(client, tenant_id)
    mcp_installs.announce_installed(tenant_id, changed, removed)
    return True


def set_questions(tenant_id: str, server_id: str, allowed: bool, *, actor: str) -> bool:
    """Set whether an installed server may ask the organization's people questions while one of its tools runs;
    True when that changed anything.

    Its Audit row is written first (who turned it on or off). Then the install is written and the organization's
    installed servers are rewritten, which is where a worker reads it before it shows a question
    (``mcp.asks.cannot_ask``). A running server keeps running. 404 for a server the organization does not run.
    """
    changed = _set_install_choice(
        tenant_id, server_id, field="questions_off", value=not allowed, audit_type=AUDIT_QUESTIONS_SET, actor=actor,
        detail="may ask people questions during a tool call: on" if allowed
        else "may ask people questions during a tool call: off (its questions are declined)")
    if changed:
        logger.info("tenant_server_questions_set", tenant_id=tenant_id, server_id=server_id, allowed=bool(allowed),
                    actor=actor)
    return changed


def set_trust_changes(tenant_id: str, server_id: str, trusted: bool, *, actor: str) -> bool:
    """Set whether the organization trusts an installed server, its own or a gallery one, to change its tools while
    it runs; True when that changed anything.

    A review decision: its Audit row is written first (who turned it on or off). Then the install is written,
    the organization's view of the server and each person's, kept under the other rule, are dropped, the
    organization's installed
    servers are rewritten and its running workers told. A running server keeps running: each worker's next call
    sends its seat the new review, and the seat swaps its hold in place (``mcp.stream_link_client``,
    ``seat.mcp_stream_link``). The caller then has the platform bring the tool search in step
    (``sync_tool_search``). 404 for a server the organization does not run.
    """
    from motet.core.mcp.tool_lists import clear_person_views_sync, clear_tool_view_sync

    def _drop_views() -> None:
        clear_tool_view_sync(server_id, tenant_id=tenant_id)
        clear_person_views_sync(server_id, tenant_id=tenant_id)

    changed = _set_install_choice(
        tenant_id, server_id, field="trust_changes", value=bool(trusted), audit_type=AUDIT_TRUST_SET, actor=actor,
        after_write=_drop_views,
        detail="trusted to change its tools while it runs: on" if trusted
        else "trusted to change its tools while it runs: off (held to its review)")
    if changed:
        logger.info("tenant_server_trust_changes_set", tenant_id=tenant_id, server_id=server_id,
                    trusted=bool(trusted), actor=actor)
    return changed


async def sync_tool_search(deployer: "Deployer", tenant_id: str, server_id: str) -> None:
    """Have the platform write the server's entries in the organization's tool search again, after its trust
    changed and its view was dropped (``core.announce_mcp_tools_changed``).

    A failure is logged, never raised: the setting is saved and the workers were told; the entries follow at the
    server's next announcement or publish.
    """
    from motet.core.commands.command_data_classes import AnnounceMcpToolsChangedData

    try:
        answer = await deployer.announce_tools(AnnounceMcpToolsChangedData(tenant_id=tenant_id, service_id=server_id))
    except Exception as exc:
        logger.error("tenant_server_tool_search_sync_failed", tenant_id=tenant_id, server_id=server_id,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return
    logger.info("tenant_server_tool_search_synced", tenant_id=tenant_id, server_id=server_id,
                discovery=(answer or {}).get("discovery"))


def store_key(vault: Any, tenant_id: str, server_id: str, key: str, *, actor: str) -> None:
    """Store the organization's key for the server (its Audit row first): ``mcp_server:<id>:key``."""
    from motet.core.mcp.remote_servers import key_credential_id
    from motet.core.security.vault_service import CredentialScope, CredentialType

    audit(AUDIT_KEY_SET, tenant_id, server_id, actor, "key set")
    stored = vault.store_credential(
        credential_id=key_credential_id(server_id), credential_data={"api_key": key},
        credential_type=CredentialType.API_KEY, scope=CredentialScope.TENANT,
        principal_id=actor, tenant_id=tenant_id,
        description=f"Key for the remote MCP server {server_id}")
    if not stored:
        raise TenantServerError(f"The key for {server_id} could not be stored", status=500)
    _announce_key(tenant_id, server_id, "mcp.auth_updated")


def read_key(vault: Any, tenant_id: str, server_id: str, *, actor: str) -> str:
    """The organization's stored key for the server, or "" when none is stored.

    A stored key that cannot be used (refused, expired, or a row without a key) is a ``TenantServerError`` naming
    why, logged at warning; a vault that cannot be read raises as the vault does (``VaultUnavailable``).
    """
    from motet.core.mcp.remote_servers import key_credential_id
    from motet.core.security.vault_service import CredentialAccessRequest

    credential_id = key_credential_id(server_id)
    found = vault.retrieve_credential(CredentialAccessRequest(
        principal_id=actor, tenant_id=tenant_id, credential_key=credential_id))
    if found.success:
        key = str((found.credential_data or {}).get("api_key") or "")
        if key:
            return key
        reason = "its row holds no key"
    elif vault.credential_exists(credential_id, tenant_id):
        reason = str(found.error_message or "the vault refused it")
    else:
        return ""
    logger.warning("tenant_server_key_unusable", tenant_id=tenant_id, server_id=server_id, reason=reason)
    raise TenantServerError(f"The stored key for {server_id} cannot be used ({reason}); set its key again")


def key_stored(vault: Any, tenant_id: str, server_id: str) -> bool:
    from motet.core.mcp.remote_servers import key_credential_id

    return bool(vault.credential_exists(key_credential_id(server_id), tenant_id))


def delete_key(vault: Any, tenant_id: str, server_id: str, *, actor: str) -> bool:
    from motet.core.mcp.remote_servers import key_credential_id

    deleted = bool(vault.delete_credential(key_credential_id(server_id), actor, tenant_id))
    if deleted:
        _announce_key(tenant_id, server_id, "mcp.auth_revoked")
    return deleted


def _end_seats(tenant_id: str, server_id: str, *, why: str) -> None:
    """A stream-link server's seats run with the key they were started with: the sweep discards them."""
    from motet.core.mcp import server_control

    try:
        server_control.end_seats(tenant_id, server_id)
    except Exception as exc:
        # The key is stored; a running seat keeps the old one until it is released.
        logger.error("tenant_server_seats_end_failed", tenant_id=tenant_id, server_id=server_id, why=why,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)


def _announce_key(tenant_id: str, server_id: str, kind: str) -> None:
    """End the server's running seats, so no bridge keeps the old key, and announce the change."""
    from motet.core.workers.events import global_bus
    from motet.core.workers.observers import EventPriority

    _end_seats(tenant_id, server_id, why="remote_server_key")
    try:
        global_bus.publish({
            "kind": kind, "source": "remote_server_key", "priority": EventPriority.HIGH.value,
            "data": {"service_id": server_id, "principal_id": None, "tenant_id": tenant_id, "project_id": None,
                     "status": "authorized" if kind == "mcp.auth_updated" else "revoked"},
        })
    except Exception as exc:
        # The key is stored; a running instance keeps the old one until it restarts.
        logger.error("tenant_server_key_announce_failed", tenant_id=tenant_id, server_id=server_id, kind=kind,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)



# --- What the routes run: review, turn on, set a key, remove ----------------------------------------------------


class Deployer(Protocol):
    """The deploy commands a change runs, as the admin who asked (the API's ``/api/v1/deploy`` commands).

    Each answers the command's data or raises what the API answers with when the command fails.
    """

    async def publish(self, data: Any) -> Dict[str, Any]:
        """Run ``deploy_bundle_upload`` with ``DeployBundleUploadData``."""
        ...

    async def install(self, data: Any) -> Dict[str, Any]:
        """Run ``install_bundle`` with ``InstallBundleData``."""
        ...

    async def undeploy(self, data: Any) -> Dict[str, Any]:
        """Run ``undeploy_bundle`` with ``UndeployBundleData``."""
        ...

    async def announce_tools(self, data: Any) -> Dict[str, Any]:
        """Run ``announce_mcp_tools_changed`` with ``AnnounceMcpToolsChangedData``."""
        ...


@dataclass
class ServerChoice:
    """What an admin turns a server on with: how it runs and signs in, who shares it, and its reviewed tools."""

    kind: str = KIND_REMOTE
    url: str = ""
    # An image server's image block (ref or package, command, args, env, key_env, size_class, signed_by).
    image: Optional[Dict[str, Any]] = None
    auth: str = "none"
    key: Optional[str] = None
    key_header: str = ""
    visibility: str = "tenant"
    lifetime: str = "idle_timeout"
    tools: Optional[List[Dict[str, Any]]] = None
    description: str = ""
    # Whether the organization trusts the server to change its tools while it runs; None keeps what it has.
    trust_changes: Optional[bool] = None
    # Whether the server may ask people questions while one of its tools runs; None keeps what it has.
    questions: Optional[bool] = None


def server_id_refusal(server_id: str) -> Optional[str]:
    """Why ``server_id`` cannot be one of the organization's own servers (a reserved or platform id), or None."""
    from motet.core.bundles.deploy import tenant_server_id_refusal
    from motet_sdk.bundle_types import mcp_server_id_problem

    return mcp_server_id_problem(server_id, server_id) or tenant_server_id_refusal(server_id)


def _require_server_id(server_id: str) -> None:
    refusal = server_id_refusal(server_id)
    if refusal:
        raise TenantServerError(refusal)


def refuse_with_dependents(tenant_id: str, server_id: str) -> None:
    """``TenantServerError`` (422) naming them when an installed package of the organization names the server in
    ``depends_on``: checked before anything is removed or audited, since the uninstall would refuse it."""
    from motet.core.bundles.dependencies import dependents

    found = dependents(_redis(), tenant_id, [server_id])
    if found:
        raise TenantServerError(
            f"{server_id} is not removed: {tenant_id} runs {', '.join(found)}, which "
            f"{'depend' if len(found) > 1 else 'depends'} on it. Uninstall "
            f"{'them' if len(found) > 1 else 'it'} first, in Packages")


def image_server(image: Optional[Dict[str, Any]], *, visibility: str = "tenant", lifetime: str = "idle_timeout",
                 tools: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """An image server's ``server.yaml`` from the admin's image block; no ``tools`` is a draft for review."""
    if image is None or bool(image.get("ref")) == bool(image.get("package")) or \
            (image.get("ref") and not image.get("command")):
        raise TenantServerError("A server in its own seat names an image and its program "
                                "(image.ref, image.command) or a package (image.package)")
    return image_server_definition(
        ref=str(image.get("ref") or ""), command=str(image.get("command") or ""), args=list(image.get("args") or []),
        env=dict(image.get("env") or {}), key_env=str(image.get("key_env") or ""), visibility=visibility,
        size_class=str(image.get("size_class") or "small"), tools=tools, signed_by=image.get("signed_by"),
        lifetime=lifetime, package=image.get("package") or None)


def sign_in_state(vault: Any, tenant_id: str, found: Dict[str, Any]) -> Dict[str, Any]:
    """A listed server with whether its key is stored (a key server) and how many people connected (OAuth)."""
    stored = found["auth"] == "key" and key_stored(vault, tenant_id, found["server_id"])
    connected = connected_people(vault, tenant_id, found["server_id"]) if found["auth"] == "oauth" else None
    return {**found, "key_stored": stored, "connected": connected}


async def publish_version(deployer: Deployer, tenant_id: str, server_id: str, server: Dict[str, Any],
                          description: str = "") -> Dict[str, Any]:
    """Publish the server as the organization's own mcp bundle's next version (a draft is published, never
    installed); the publish command's data."""
    from motet.core.bundles.deploy_models import BundleTargeting, DeployBundleUploadData
    from motet.core.mcp.mcp_bundle import bundle_zip_b64

    version = await asyncio.to_thread(next_version, tenant_id, server_id)
    files = bundle_files(server_id, server, version=version, description=description)
    return await deployer.publish(DeployBundleUploadData(
        zip_b64=bundle_zip_b64(files), targeting=BundleTargeting(tenant_ids=[tenant_id]), publisher=tenant_id))


async def _listing_key(vault: Any, tenant_id: str, server_id: str, auth: str, key: Optional[str], *, actor: str,
                       project_id: Optional[str]) -> str:
    """What the server is listed with: the key given or stored, or for OAuth the admin's own access token."""
    if auth == "oauth":
        return await admin_token(tenant_id, server_id, principal_id=actor, project_id=project_id)
    if auth != "key":
        return ""
    return key or await asyncio.to_thread(read_key, vault, tenant_id, server_id, actor=actor)


def _sign_in_record(tenant_id: str, server_id: str) -> Optional[Dict[str, Any]]:
    from motet.core.security.oauth_manager import get_oauth_manager

    return get_oauth_manager().remote_sign_in_record(server_id, tenant_id)


async def review_listing(deployer: Deployer, vault: Any, tenant_id: str, server_id: str, choice: ServerChoice, *,
                         actor: str, project_id: Optional[str]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The server's tools for review, each with what changed since a review of a server already on, and the
    turned-on tools it no longer lists.

    A remote server is listed with the key given (or stored), or the admin's own sign-in; an image server by
    publishing a draft version (its earlier drafts deleted first), which publish copies, checks and lists in an
    MCP server seat of the organization's.
    """
    if choice.kind == KIND_IMAGE:
        _require_server_id(server_id)
        await asyncio.to_thread(_require_seat_class, tenant_id, server_id, choice.image)
        await asyncio.to_thread(remove_drafts, tenant_id, server_id)
        published = await publish_version(deployer, tenant_id, server_id, image_server(choice.image))
        tools = [listed_entry(t) for t in published.get("listed") or [] if isinstance(t, dict)]
    else:
        key = await _listing_key(vault, tenant_id, server_id, choice.auth, choice.key, actor=actor,
                                 project_id=project_id)
        tools = await list_server_tools(server_id, choice.url, auth=choice.auth, key=key, key_header=choice.key_header)
    existing = await asyncio.to_thread(tenant_server, tenant_id, server_id)
    changes = review_changes(existing["tools"], tools) if existing else {}
    change_of = {name: kind for kind in ("new", "schema_changed", "description_changed")
                 for name in changes.get(kind, [])}
    return [{**t, "change": change_of.get(t["name"])} for t in tools], list(changes.get("removed", []))


async def turn_on(deployer: Deployer, vault: Any, tenant_id: str, server_id: str, choice: ServerChoice, *,
                  actor: str, project_id: Optional[str]) -> Dict[str, Any]:
    """Turn the server on, or change it, with the admin's review; the server as listed afterwards.

    The id must be the organization's to use and, for a new server, within its cap; an OAuth server needs its
    sign-in set up (409 without). Tools too large to offer are marked ``unfit``. A remote server is listed again and
    refused when a reviewed tool is gone or changed shape; an OAuth one runs per user. The instance scope must be
    one a tenant's server may choose, and an image server's seat class within the organization's plan (the class
    its installed version runs in kept). Then: a new key is stored, the Audit row written, the next version published
    and installed, what the old way of signing in left dropped (only once the new version is published), the
    review's rules set, the change report cleared and, for an image server, its drafts deleted. A choice of whether
    the server is trusted to change its tools while it runs is set last (``set_trust_changes``, with its own Audit
    row); left out, the install keeps what it had.
    """
    from motet.core.mcp.package_build import package_label
    from motet.core.mcp.remote_bridge import tool_fit_problem
    from motet.core.mcp.tenant_servers import own_scope_problem
    from motet.core.mcp.tool_review import listing_mismatch

    _require_server_id(server_id)
    existing = await asyncio.to_thread(tenant_server, tenant_id, server_id)
    if existing is None and await asyncio.to_thread(server_count, tenant_id) >= max_servers():
        raise TenantServerError(f"The organization has {max_servers()} servers of its own, as many as it may; "
                                "remove one first", status=409)
    image = choice.kind == KIND_IMAGE
    auth = ("key" if choice.image is not None and choice.image.get("key_env") else "none") if image else choice.auth
    record = await asyncio.to_thread(_sign_in_record, tenant_id, server_id) if auth == "oauth" else None
    if auth == "oauth" and record is None:
        raise TenantServerError(f"Set up {server_id}'s sign-in first, then connect your account", status=409)
    if record is not None:
        # The sign-in's definition is the record's: written again (unchanged, no new revision) so the server
        # never runs naming an entry its organization does not define.
        await asyncio.to_thread(write_sign_in_definition, tenant_id, server_id, record, actor=actor)
    tools = [{**t, "state": "unfit"} if tool_fit_problem(t) else dict(t) for t in choice.tools or []]
    if image:
        server = image_server(choice.image, visibility=choice.visibility, lifetime=choice.lifetime, tools=tools)
        await asyncio.to_thread(_require_seat_class, tenant_id, server_id, choice.image)
        where = server["source"].get("ref") or package_label(server["source"])
    else:
        key = await _listing_key(vault, tenant_id, server_id, auth, choice.key, actor=actor, project_id=project_id)
        listed = await list_server_tools(server_id, choice.url, auth=auth, key=key, key_header=choice.key_header)
        # An OAuth server's instances hold one person's token each.
        visibility = "user" if auth == "oauth" else choice.visibility
        server = server_definition(url=choice.url, auth=auth, visibility=visibility, tools=tools,
                                   key_header=choice.key_header if auth == "key" else "", oauth=record,
                                   lifetime=choice.lifetime)
        mismatch = listing_mismatch(server, listed)
        if mismatch:
            raise TenantServerError(mismatch)
        where = choice.url
    scope = own_scope_problem(server)
    if scope:
        raise TenantServerError(f"{server_id} cannot run that way: {scope}")
    if choice.key and auth == "key":
        await asyncio.to_thread(store_key, vault, tenant_id, server_id, choice.key, actor=actor)
    offered = sorted(t["name"] for t in tools if t.get("state") == "offered")
    was = existing["auth"] if existing else auth
    switched = f", signs in with {auth} (was {was})" if was != auth else ""
    await asyncio.to_thread(audit, AUDIT_REVIEWED if existing else AUDIT_ADDED, tenant_id, server_id, actor,
                            f"{where}, offers {', '.join(offered) or 'no tools'}{switched}")
    await publish_version(deployer, tenant_id, server_id, server, description=choice.description)
    await drop_old_sign_in(vault, tenant_id, server_id, was=was, now=auth, actor=actor)
    await asyncio.to_thread(apply_review_rules, tenant_id, server_id, tools, actor=actor)
    await asyncio.to_thread(clear_tool_changes, tenant_id, server_id)
    if image:
        await asyncio.to_thread(remove_drafts, tenant_id, server_id)
    if choice.trust_changes is not None and await asyncio.to_thread(
            set_trust_changes, tenant_id, server_id, choice.trust_changes, actor=actor):
        await sync_tool_search(deployer, tenant_id, server_id)
    if choice.questions is not None:
        await asyncio.to_thread(set_questions, tenant_id, server_id, choice.questions, actor=actor)
    found = await asyncio.to_thread(tenant_server, tenant_id, server_id)
    if found is None:
        raise TenantServerError(f"{server_id} was published but is not listed", status=500)
    return found


async def set_key(vault: Any, tenant_id: str, server_id: str, key: str, *, actor: str) -> Dict[str, Any]:
    """Store a key server's new key: a remote server's once a listing with it succeeds; an image server's at once
    (its next instance starts with it). The server as listed; 404 for no such key server."""
    found = await asyncio.to_thread(tenant_server, tenant_id, server_id)
    if found is None or found["auth"] != "key":
        raise TenantServerError(f"No key server {server_id!r}", status=404)
    if found["kind"] == KIND_REMOTE:
        await list_server_tools(server_id, found["url"], auth="key", key=key, key_header=found["key_header"])
    await asyncio.to_thread(store_key, vault, tenant_id, server_id, key, actor=actor)
    return found


async def uninstall(deployer: Deployer, vault: Any, tenant_id: str, server_id: str, *, publisher: str, detail: str,
                    actor: str, installed: bool, owns_key: bool) -> Tuple[List[str], bool]:
    """Take an MCP server away from the organization: (the review rules removed, whether its key was deleted).

    Refused (422, naming them) while an installed package depends on it; then the Audit row, the undeploy of
    ``publisher``'s package for the organization (when installed), the views kept of its tools (the
    organization's and each person's), the review's rules and, when it ``owns_key``, the organization's key for it.
    """
    from motet.core.bundles.deploy_models import UndeployBundleData

    if installed:
        await asyncio.to_thread(refuse_with_dependents, tenant_id, server_id)
    await asyncio.to_thread(audit, AUDIT_REMOVED, tenant_id, server_id, actor, detail)
    if installed:
        await deployer.undeploy(UndeployBundleData(bundle_id=server_id, tenant_ids=[tenant_id], publisher=publisher))
    await asyncio.to_thread(clear_tool_views, tenant_id, server_id)
    rules = await asyncio.to_thread(remove_review_rules, tenant_id, server_id, actor=actor)
    key_deleted = bool(owns_key) and bool(await asyncio.to_thread(delete_key, vault, tenant_id, server_id, actor=actor))
    return rules, key_deleted


async def remove(deployer: Deployer, vault: Any, tenant_id: str, server_id: str, *, actor: str) -> Dict[str, Any]:
    """Remove one of the organization's own servers: uninstall it, then its versions, its key or sign-in (and every
    member's token) and its change report; a sign-in set up for a server never turned on is removed alone.

    What was removed: ``server_id``, ``removed_versions`` (counted before the undeploy, which deletes them itself),
    ``removed_rules``, ``key_deleted``, ``tokens_deleted``, ``tokens_revoked``. 404 for no such server.
    """
    found = await asyncio.to_thread(tenant_server, tenant_id, server_id)
    if found is None:
        if await asyncio.to_thread(_sign_in_record, tenant_id, server_id) is None:
            raise TenantServerError(f"No server {server_id!r}", status=404)
        await asyncio.to_thread(audit, AUDIT_REMOVED, tenant_id, server_id, actor, "sign-in only")
        signed = await remove_sign_in(vault, tenant_id, server_id, actor=actor)
        return {"server_id": server_id, "removed_versions": 0, "removed_rules": [], "key_deleted": False, **signed}
    versions = await asyncio.to_thread(version_count, tenant_id, server_id)
    rules, key_deleted = await uninstall(deployer, vault, tenant_id, server_id, publisher=tenant_id,
                                         detail=found["url"], actor=actor, installed=found["enabled"], owns_key=True)
    signed = {"tokens_deleted": 0, "tokens_revoked": 0}
    if found["auth"] == "oauth":
        signed = await remove_sign_in(vault, tenant_id, server_id, actor=actor)
    await asyncio.to_thread(remove_versions, tenant_id, server_id)
    await asyncio.to_thread(clear_tool_changes, tenant_id, server_id)
    return {"server_id": server_id, "removed_versions": versions, "removed_rules": rules, "key_deleted": key_deleted,
            **signed}

__all__ = [
    "AUDIT_ADDED", "AUDIT_KEY_SET", "AUDIT_REMOVED", "AUDIT_REVIEWED", "AUDIT_SIGN_IN_SET", "Deployer", "KIND_IMAGE",
    "KIND_REMOTE", "ProbeResult", "REVIEW_NOTE", "ServerChoice", "TenantServerError", "admin_token",
    "apply_review_rules", "audit", "bundle_files", "clear_tool_changes", "clear_tool_views", "connected_people", "delete_key",
    "drop_old_sign_in", "image_block", "sign_in_entry_taken", "image_server", "image_server_definition", "key_stored", "list_server_tools",
    "listed_entry", "max_servers", "next_version", "prepare_sign_in", "probe", "publish_version", "read_key",
    "refuse_with_dependents", "remove", "remove_drafts", "remove_review_rules", "remove_sign_in", "remove_versions",
    "sign_in_entry", "write_sign_in_definition",
    "review_changes", "review_listing", "server_count", "server_definition", "server_id_refusal", "set_key",
    "set_questions", "set_trust_changes", "sync_tool_search", "AUDIT_QUESTIONS_SET", "AUDIT_TRUST_SET",
    "sign_in_state", "store_key", "tenant_server", "tenant_servers", "tool_changes", "turn_on", "uninstall",
    "version_count",
]
