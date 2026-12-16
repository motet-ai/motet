"""
Motet - OAuth Manager

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    OAuth Manager for the Motet distributed framework.
    Manages OAuth flows for MCP servers, including token storage, refresh,
    and validation. Uses Redis for thread-safe, distributed state management.

Dependencies:
    - typing: Type hints and annotations
    - structlog: Structured logging
    - motet.core.mcp.remote_oauth: the token, refresh, revocation and token-info requests
    - redis.asyncio: the async Valkey client for a sign-in's pending state, asked for at each use
    - vault_client: Credential storage and retrieval

Usage:
    from motet.core.security.oauth_manager import get_oauth_manager
    
    oauth_manager = get_oauth_manager()
    auth_url, state = await oauth_manager.initiate_oauth(
        server_id="google_workspace",
        redirect_uri="https://example.com/callback",
        principal_id="user123",
        tenant_id="org456"
    )

Notes:
    - Thread-safe: pending sign-in states are platform Valkey keys
      (``motet:auth:oauth_pending_state:{state}``, ten minutes): the callback
      that reads one learns the tenant from it
    - Per-user tokens: stored, read, refreshed and deleted only at
      oauth:tokens:{server_id}:{tenant_id}:{project_id}:{principal_id}
      (``oauth_tokens_key``); there is no tenant, project or global token
      key. A sign-in is a person's lockbox entry: it serves every project
      of the organization (the project part is ``_all``,
      ``lockbox.ALL_PROJECTS``) or is one project's own, used there in
      place of the other. ``initiate_oauth(every_project=...)`` chooses;
      left unsaid, a project that has its own sign-in replaces it and any
      other signs in for every project. ``sign_in_project`` names the
      project part of the sign-in a project uses. ``oauth_tokens_base_key`` is what a credential mapping names and
      ``oauth_tokens_tenant_prefix`` finds a tenant's rows
    - Where a sign-in goes is ``oauth_config_for(server_id, tenant_id)``:
      the ``sign_in`` block of the service's definition
      (``lockbox_services.sign_in``: the platform's template or the
      organization's own), whether or not an MCP server that uses it is
      installed. A definition that is a remote MCP server's sign-in
      (``mcp_server``) signs in with that server's sign-in record
      (``mcp_server:<server>:client``, written by the remote servers API),
      which holds its client and ``resource``; one with no record has no
      sign-in. Initiate, complete, refresh and revoke all read it
    - What a sign-in holds: the row's ``scope``, the space-separated list
      the provider's token answer names, or the list the sign-in asked for
      when the answer names none (OAuth's meaning of leaving it out); a
      refresh that names none keeps the row's. ``recorded_scopes`` reads it
    - ``initiate_oauth(add_scopes=...)`` is a reconnect that adds scopes:
      it asks for what the sign-in it replaces holds of the service's list
      and for those scopes, so what else uses the sign-in keeps working. A
      scope off the service's list is refused. A sign-in that records no
      scopes is replaced by one that asks for the whole list
    - Every token, refresh and revocation request goes through
      ``mcp.remote_oauth`` (the endpoint rule and pinned connect, a timeout
      and a size cap) with ``_token_record(config)``: a remote server's
      record, or a template's endpoints with the platform's client
      (``oauth:client_credentials:<id>``, sent in the form). Token rows hold
      no client id or secret
    - A remote server's sign-in sends PKCE (S256, the verifier kept with the
      state) and ``resource`` and returns to the one callback
      ``/api/v1/oauth/callback`` (``redirect_uri_for``). A template's
      sign-in keeps its own callback and sends the template's ``params``
      (Google's offline access); the sign-in's own parameters (redirect,
      state, client, PKCE) are set after them, so none can stand in for one
    - A sign-in an organization's admin defined with the organization's own
      client (``lockbox_services.is_own_sign_in``) sends PKCE (S256) and its
      ``params`` and returns to ``/api/v1/oauth/{entry}/callback``; its token,
      refresh and revocation requests carry the organization's client, whose
      secret ``_token_record`` reads from the organization's lockbox when a
      request is sent. A token answer from its provider keeps only the fields
      a sign-in uses, each bounded in size. Its row keeps the token address it
      was made with (``_token_url``) beside its stamp
    - A sign-in's state keeps where it started: the definition's generation
      and revision, the token address and the client id
      (``STATE_SIGN_IN_FIELDS``). The callback refuses with ``SignInChanged``
      ("... changed this service while you were signing in. Sign in again")
      when any of them is not the same now, for every kind of sign-in, so a
      code is never exchanged at another address or for another client
    - A sign-in is tied to the browser that started it: the route sets a
      cookie (``binder_cookie_name(state)``) holding a binder whose hash the
      state keeps (``new_binder``, ``binder_hash``); the callback exchanges
      the code only with it (``binder``), else raises ``SignInNotConfirmed``
      and keeps the state until the person who started it confirms
      (``confirmed_by``; anyone else is ``SignInWrongPerson``)
    - An organization's own sign-in returns to its organization's address
      (``organization_callback_url``); its callback names the organization
      (``callback_tenant``), which must be the state's, and it comes back
      to no other address
    - Token validation: a template's ``tokeninfo_url``, when its
      ``sign_in`` names one, is asked with the token in a form POST (never in
      a URL or a log line), through the same guarded request. A template
      whose sign-in names none and that has a check request (GitHub's
      ``GET /user``) is checked with that request (``lockbox.run_check``):
      200 valid, 401 rejected, anything else no verdict
    - The status check (``get_oauth_status``) refreshes a due token
      before it asks the provider about it, so a sign-in whose access
      token ran out and whose refresh token works stays connected. A
      refresh that gives no verdict raises ``TokenValidationUnavailable``
      and the stale token is not checked.
    - Needs reconnect: a refresh the provider refuses (4xx) or a token
      the provider rejects (a 4xx from ``tokeninfo_url``) marks the
      connection in the organization's index (``connection_health``) and
      the row (``_needs_reauth``); new tokens or a delete clear both. New
      tokens also get a new revision in the row (``_revision``,
      ``lockbox_revisions``); the same tokens stored again with the mark
      keep theirs. A
      ``tokeninfo_url`` that cannot be reached, answers 5xx or answers
      something that is not a JSON object raises ``TokenValidationUnavailable``
      and marks nothing
    - A sign-in to an organization's own service (an ``org_`` id) is
      stamped at its callback with the definition's generation and revision
      (``_service_generation``, ``_service_revision``), which every refresh
      keeps; a refresh of one made at any other, or with another token
      address, sends nothing to the token address and marks it for
      reconnecting (``organization_changed_service``). Nothing of such a
      sign-in is revoked at a revocation address, or checked at a check
      address, the organization named after it was made
    - A code the provider does not exchange for tokens raises
      ``TokenExchangeRefused``: one plain sentence for the sign-in page,
      with what the provider answered in the log
      (``oauth_token_exchange_refused``), never on the page
    - Token reads (``get_tokens``, ``remote_sign_in_record``,
      ``platform_client``, the one reader of the platform's client) raise ``VaultUnavailable`` when the vault cannot
      be read; None means the row is absent
    - The account a sign-in acts as: the ``email`` a template's
      ``tokeninfo_url`` answers, or the account its check request names
      (GitHub's ``login``); a completed sign-in keeps it on the token row
      as ``account`` and a refresh carries it over. A token check that cannot be made stores no
      account and never fails the sign-in
    - One refresh of a sign-in at a time: ``refresh_tokens`` holds
      ``motet:auth:oauth_refresh_lock:{tenant}:{service}:{project}:{principal}``
      (platform Valkey, ``REFRESH_LOCK_TTL_SECONDS``, taken with the
      synchronous client ``lock_redis`` so it holds on any event loop),
      waiting up to
      ``REFRESH_LOCK_WAIT_SECONDS`` for another caller's, because a single
      use refresh token (GitHub's) is refused when spent twice.
      ``only_if_due`` answers the stored tokens when the waiter finds them
      fresh. A refusal is a 4xx or a 200 that names an ``error``
      (GitHub's ``bad_refresh_token``); a refusal after another caller
      stored a new refresh token answers those tokens and marks nothing. A
      lock that cannot be taken is logged and the refresh goes ahead
    - A completed sign-in replaces a token pasted for the same service at
      the same place (``Lockbox.drop_token_row``), for a template that
      takes both kinds
    - ``platform_client`` reads the platform's OAuth client row (None when
      absent): the Lockbox API offers a template's sign-in only where it is
      stored, and builds an app's install link from its ``slug``
    - Refresh on use: ``token_due`` says a token is expired or within
      ``TOKEN_REFRESH_MARGIN_SECONDS`` of it; the worker that starts the person's
      instance refreshes such a token first, within their own call (a
      seat asks the API, ``POST /api/v1/vault/oauth-refresh``).
      ``refresh_due`` and ``refresh_if_due`` are that check and refresh for
      every caller. There is no background refresher
    - Integrates with distributed architecture and event system
"""


import asyncio
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional, Sequence, Tuple
from datetime import datetime, timedelta
import secrets
import structlog
from urllib.parse import urlencode
import json

from .lockbox_services import STAMP_FIELDS as _STAMP_FIELDS
from .vault_client import get_vault_client
from motet.core.commands.base import CommandContext
from motet.core.distributed.tenant_keys import normalize_tenant_id
from ..distributed.redis_manager import get_redis_client, get_sync_redis_client

from .system_principals import (
    SYSTEM_PRINCIPAL_OAUTH_MANAGER as SYSTEM_PRINCIPAL_ID,
    SYSTEM_TENANT_ID,
    SYSTEM_PROJECT_ID,
)

logger = structlog.get_logger(__name__)

# An access token this close to its expiry is refreshed before it is used.
TOKEN_REFRESH_MARGIN_SECONDS = 300
# A pending sign-in's state: platform Valkey, as the callback that reads it has no tenant until it does.
PENDING_STATE_KEY_PREFIX = "motet:auth:oauth_pending_state:"
# One sign-in's refresh while it runs (platform Valkey): a single-use refresh token is spent once.
REFRESH_LOCK_KEY_PREFIX = "motet:auth:oauth_refresh_lock:"
REFRESH_LOCK_TTL_SECONDS = 30
REFRESH_LOCK_WAIT_SECONDS = 10.0


class SignInChanged(ValueError):
    """The service's sign-in changed between a sign-in's start and its callback: the person signs in again.

    Its words are what the person's sign-in page says.
    """

    def __init__(self, server_id: str, *, organization: bool) -> None:
        self.server_id = server_id
        who = "Your organization changed this service" if organization else "This service changed"
        super().__init__(f"{who} while you were signing in. Sign in again.")


class SignInNotConfirmed(ValueError):
    """The callback came to a browser that holds no binder for this sign-in (``binder_cookie_name``): the code is not
    exchanged until the person signed in to Motet in that browser confirms it is theirs (``confirmed_by``). The state
    is kept for that."""

    def __init__(self, server_id: str, tenant_id: str) -> None:
        self.server_id = server_id
        self.tenant_id = tenant_id
        super().__init__("Confirm in Motet that this sign-in is yours to finish it.")


class SignInWords(ValueError):
    """A sign-in refusal worded for the person: the sign-in page shows its words. Every other error's text stays in
    the log, and the page says a plain sentence (``oauth.SIGN_IN_FAILED_WORDS``)."""


class TokenExchangeRefused(SignInWords):
    """The provider did not give tokens for the sign-in's code. Its words are one plain sentence for the sign-in page;
    what the provider answered is logged (``oauth_token_exchange_refused``), never shown."""

    def __init__(self, server_id: str, title: str = "") -> None:
        self.server_id = server_id
        super().__init__(f"{title or 'The service'} did not accept the sign-in, so nothing was saved. "
                         "Close this window and sign in again.")


def _service_title(server_id: str, tenant_id: Optional[str]) -> str:
    """The service's title for a sign-in page sentence; "" when its definition cannot be read."""
    try:
        from .lockbox_services import service_definition

        found = service_definition(server_id, tenant_id)
    except Exception as exc:
        logger.warning("oauth_service_title_unread", server_id=server_id, error_type=type(exc).__name__)
        return ""
    return found.title if found is not None else ""


class SignInWrongPerson(ValueError):
    """The person who confirmed a sign-in is not the one who started it: nothing is stored."""

    def __init__(self) -> None:
        super().__init__("This sign-in was started by someone else, so nothing was saved. Start your own from Motet.")


#: The browser cookie that ties a sign-in's callback to the browser that started it: its name carries a hash of the
#: state, its value is a random binder whose hash the state keeps (``binder_hash``).
BINDER_COOKIE_PREFIX = "motet_oauth_"
BINDER_COOKIE_PATH = "/api/v1/oauth"
#: The path a sign-in the organization's admin defined returns to: the organization is in it, so a client registered
#: for one organization never sends a code to another's address.
ORGANIZATION_CALLBACK_PATH = "/api/v1/oauth/organizations/{tenant}/{entry}/callback"


def _digest(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def binder_cookie_name(state: str) -> str:
    """The cookie that holds a sign-in's binder: named for the state (a hash of it, never the state itself)."""
    return f"{BINDER_COOKIE_PREFIX}{_digest(state)[:24]}"


def new_binder() -> Tuple[str, str]:
    """A fresh binder for one sign-in and the hash its state keeps: (value for the cookie, hash)."""
    value = secrets.token_urlsafe(32)
    return value, _digest(value)


def binder_matches(value: Optional[str], expected_hash: str) -> bool:
    """Whether the browser's binder is the one the sign-in's state was started with."""
    return bool(value) and bool(expected_hash) and secrets.compare_digest(_digest(value or ""), expected_hash)


#: The fields a sign-in's state keeps of where it started (``initiate_oauth``), which its callback must still find.
STATE_SIGN_IN_FIELDS = (*_STAMP_FIELDS, "token_url", "client_id")
#: A pending state keeps the ``iss`` its callback named when it waits for the starter's confirmation (RFC 9207); ""
#: when the callback named none.
CALLBACK_ISSUER_FIELD = "callback_iss"
#: A token row of an organization's sign-in keeps the token address it was made with, beside its stamp; a row that
#: names none is held to no address, so nothing of it is sent anywhere and the person signs in again.
SIGN_IN_TOKEN_URL_FIELD = "_token_url"
#: What a token answer of an organization's own sign-in may put in the person's row, and the longest value kept.
OWN_SIGN_IN_TOKEN_FIELDS = ("access_token", "refresh_token", "token_type", "expires_in", "scope")
MAX_TOKEN_FIELD = 16 * 1024
#: The longest life a token answer's ``expires_in`` is taken for.
MAX_EXPIRES_IN_SECONDS = 366 * 24 * 3600


def organization_callback_url(base_url: str, tenant_id: str, entry: str) -> str:
    """Where a sign-in the organization's admin defined returns: its organization's own path, which the admin
    registers with the provider for the organization's client."""
    path = ORGANIZATION_CALLBACK_PATH.format(tenant=tenant_id, entry=entry)
    return f"{base_url.rstrip('/')}{path}"


def _expires_at(raw: Any) -> str:
    """When a token answer's ``expires_in`` ends (ISO, UTC): an hour when it names none or no number, and never
    more than ``MAX_EXPIRES_IN_SECONDS`` away."""
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        seconds = 3600
    seconds = min(max(seconds, 0), MAX_EXPIRES_IN_SECONDS)
    return (datetime.utcnow() + timedelta(seconds=seconds)).isoformat()


class TokenValidationUnavailable(Exception):
    """The provider's token check gave no verdict (unreachable, 5xx, no JSON object): the token is neither valid nor rejected.

    Not a ``ValueError``, so a handler that replaces an unreadable token row cannot catch it.
    """

    def __init__(self, server_id: str, reason: str) -> None:
        self.server_id = server_id
        self.reason = reason
        super().__init__(f"The token check for {server_id} could not be completed: {reason}")


def token_due(expires_at: Optional[str], *, now: Optional[datetime] = None,
              margin_seconds: float = TOKEN_REFRESH_MARGIN_SECONDS) -> bool:
    """Whether a token whose ``expires_at`` (ISO, UTC) is past, or within ``margin_seconds`` of it, needs a refresh.

    False for a token with no expiry, or one that does not parse.
    """
    if not expires_at:
        return False
    try:
        expiry = datetime.fromisoformat(str(expires_at))
    except ValueError:
        return False
    if expiry.tzinfo is not None:
        expiry = expiry.replace(tzinfo=None) - (expiry.utcoffset() or timedelta(0))
    return (now or datetime.utcnow()) >= expiry - timedelta(seconds=margin_seconds)


def refresh_due(tokens: Optional[Dict[str, Any]]) -> bool:
    """Whether a stored token row should be refreshed before use: it has a refresh token and ``token_due`` holds."""
    return bool(tokens and tokens.get("refresh_token") and token_due(tokens.get("expires_at")))


def recorded_scopes(tokens: Optional[Dict[str, Any]]) -> Tuple[str, ...]:
    """The scopes a stored sign-in's row records; () for a row that records none in the form a token answer has."""
    recorded = (tokens or {}).get("scope")
    return tuple(recorded.split()) if isinstance(recorded, str) else ()


def _pkce_pair() -> Tuple[str, str]:
    """A PKCE verifier and its S256 challenge."""
    import base64
    import hashlib

    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def _template_sign_in(server_id: str, tenant_id: Optional[str] = None) -> Any:
    """The sign-in of the service ``server_id`` names, from its definition (``lockbox_services.sign_in``); None when
    it has none.

    Its ``auth_url``, ``token_url``, ``revoke_url``, ``tokeninfo_url``,
    ``scopes`` and ``params`` say where a sign-in, refresh, revocation and
    validation go. A sign-in's id is the service's entry id: a platform
    service's is the id of the MCP server that carries it, and a remote MCP
    server's is ``org_`` and its server's id.
    """
    from motet.core.security.lockbox_services import sign_in

    return sign_in(server_id, tenant_id)


@dataclass
class OAuthServerConfig:
    """Where one server's sign-in goes: its endpoints and scopes, and for a tenant's remote server its record."""

    server_id: str
    auth_url: str
    token_url: str
    scopes: List[str]
    # A tenant's remote server: its sign-in record (``remote_oauth.sign_in_record``); None for a template's sign-in.
    remote: Optional[Dict[str, Any]] = None
    # A template's revocation endpoint (a remote server's is in its record).
    revoke_url: str = ""
    # Extra authorization parameters (the template's ``params``, such as Google's offline access).
    extra_params: Dict[str, str] = field(default_factory=dict)
    # An organization's own sign-in: its client's id and how it authenticates (the secret is read when it is sent).
    organization: Optional[Dict[str, str]] = None
    tenant_id: str = ""

    @property
    def pkce(self) -> bool:
        """Whether the authorization request carries PKCE (S256): a remote server's and an organization's own."""
        return self.remote is not None or self.organization is not None


def _make_oauth_client_credentials_key(server_id: str) -> str:
    """
    Generate OAuth client credentials key in colon-separated format.
    
    Format: oauth:client_credentials:{server_id}
    Example: oauth:client_credentials:google_workspace
    """
    return f"oauth:client_credentials:{server_id}"


def _make_oauth_tokens_key(
    server_id: str,
    tenant_id: Optional[str],
    project_id: Optional[str],
    principal_id: Optional[str],
) -> str:
    """
    The vault key of one user's OAuth tokens for an MCP server.

    Format: ``oauth:tokens:{server_id}:{tenant_id}:{project_id}:{principal_id}``.
    Tokens are stored and read only at this user key; there is no tenant,
    project or global token key.

    Args:
        server_id: MCP server identifier
        tenant_id: Tenant of the user (required)
        project_id: Project the tokens belong to; empty means ``default``
        principal_id: The user (required)

    Returns:
        The credential key

    Raises:
        ValueError: tenant_id or principal_id is empty
    """
    tenant = normalize_tenant_id(tenant_id)
    project = (project_id or "").strip() or SYSTEM_PROJECT_ID
    principal = (principal_id or "").strip()
    if not tenant:
        raise ValueError("tenant_id is required for an OAuth token key")
    if not principal:
        raise ValueError("principal_id is required for an OAuth token key")
    return f"{oauth_tokens_base_key(server_id)}:{tenant}:{project}:{principal}"


def oauth_tokens_key(
    server_id: str,
    tenant_id: Optional[str],
    project_id: Optional[str],
    principal_id: Optional[str],
) -> Optional[str]:
    """The user's token key, or None when the caller names no tenant or principal (no token can match)."""
    if not normalize_tenant_id(tenant_id) or not (principal_id or "").strip():
        return None
    return _make_oauth_tokens_key(server_id, tenant_id, project_id, principal_id)


def oauth_tokens_base_key(server_id: str) -> str:
    """The base key a server's credential mapping names for its users' tokens; each read expands it to the user key."""
    return f"oauth:tokens:{server_id}"


def oauth_tokens_tenant_prefix(server_id: str, tenant_id: Optional[str]) -> str:
    """The prefix every one of a tenant's users' token keys for ``server_id`` starts with (``<project>:<principal>``
    follows)."""
    return f"{oauth_tokens_base_key(server_id)}:{normalize_tenant_id(tenant_id)}:"


class OAuthManager:
    """Manages OAuth flows for MCP servers."""
    
    def __init__(self):
        self.vault_client = get_vault_client()
        # The refresh lock's client: synchronous, so a refresh takes the lock from whatever event loop it runs on (the
        # async client belongs to the loop that first used it; the keep-awake renewal refreshes on another).
        self.lock_redis = get_sync_redis_client("oauth_refresh_lock")
        self.pending_states_ttl = 600  # 10 minutes TTL for OAuth states
        self.pending_states_key_prefix = PENDING_STATE_KEY_PREFIX
    
    @property
    def redis_client(self) -> Any:
        """The async Valkey client for a sign-in's pending state, asked for at each use and never kept. It works
        only on the worker's own loop (the API's, a command's): its pooled connections belong to the loop that
        opened them, so nothing a platform job or a thread awaits may use it. A test pins one by assigning it."""
        pinned = self.__dict__.get("_pinned_redis_client")
        return pinned if pinned is not None else get_redis_client("oauth_manager")

    @redis_client.setter
    def redis_client(self, client: Any) -> None:
        self.__dict__["_pinned_redis_client"] = client

    async def initiate_oauth(
        self,
        server_id: str,
        redirect_uri: str,
        principal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        task_id: Optional[str] = None,
        every_project: Optional[bool] = None,
        add_scopes: Optional[Sequence[str]] = None,
        binder_hash: str = "",
    ) -> Tuple[str, str]:
        """
        Initiate OAuth flow for an MCP server.
        
        Args:
            server_id: MCP server identifier (e.g., "google_workspace")
            redirect_uri: Callback URL for OAuth provider
            principal_id: Principal ID for per-user credentials (required for multi-tenant)
            tenant_id: Tenant ID for multi-tenant credential isolation
            project_id: The project the person signs in from
            every_project: True stores the sign-in for every project of the
                organization, False as ``project_id``'s own. None: the
                project's own when it has one (it is replaced), else for
                every project
            add_scopes: Scopes this sign-in adds to the one it replaces, each
                on the service's list (``_scopes_to_ask``). None asks for the
                whole list
            binder_hash: The hash of the binder the route sets as a cookie in
                the person's browser (``new_binder``); the callback exchanges
                the code only for that browser, else once the person confirms
        
        Returns:
            Tuple of (authorization_url, state)

        Raises:
            ValueError: no sign-in is set up, or ``add_scopes`` names a scope
                the service's list does not have
        """
        principal_id = (principal_id or "").strip()
        tenant_id = normalize_tenant_id(tenant_id)
        if not principal_id:
            raise ValueError("principal_id is required for initiate_oauth")
        if not tenant_id:
            raise ValueError("tenant_id is required for initiate_oauth")

        config = self.oauth_config_for(server_id, tenant_id)
        if not config:
            raise ValueError(f"No OAuth sign-in is set up for {server_id}")

        store_project = self._store_project(server_id, principal_id, tenant_id, project_id, every_project)
        scopes = self._scopes_to_ask(config, principal_id, tenant_id, store_project, add_scopes)
        from .lockbox_services import current_stamp

        # The definition the sign-in starts at: its callback is refused if the service changed meanwhile.
        stamp = await asyncio.to_thread(current_stamp, server_id, tenant_id)
        if stamp is None:
            raise ValueError(f"{server_id} is not one of the organization's services")
        client_id = self._client_id(config)
        state = secrets.token_urlsafe(32)
        state_data = {
            "server_id": server_id,
            "redirect_uri": redirect_uri,
            "principal_id": principal_id,  # For per-principal credentials
            "tenant_id": tenant_id,  # For multi-tenant credential isolation
            # Where the tokens are stored: the project's own entry, or the one for every project.
            "project_id": store_project,
            # What this sign-in asks for: what the row records when the provider's answer names no scopes.
            "scopes": scopes,
            # The project the person signed in from (the use record and the conversation's note).
            "request_project_id": (project_id or "").strip() or SYSTEM_PROJECT_ID,
            "conversation_id": conversation_id,  # For storing login success in conversation history
            "task_id": task_id,  # For conversation context
            "timestamp": datetime.utcnow().isoformat(),
            # Where the sign-in started: the callback finds the same definition, token address and client, or
            # refuses (``_refuse_changed_sign_in``).
            **stamp.fields(),
            "token_url": config.token_url,
            "client_id": client_id,
            # The browser that started it (its cookie's hash): the callback is tied to it, not to whoever opens it.
            "binder_hash": binder_hash,
        }
        # The provider's own parameters first, so none of them can stand in for the sign-in's own below.
        params: Dict[str, str] = dict(config.extra_params)
        params.update(redirect_uri=redirect_uri, response_type="code", state=state, client_id=client_id)
        if config.pkce:
            # A remote server's and an organization's own sign-in: PKCE (S256), the verifier kept with the state.
            verifier, challenge = _pkce_pair()
            state_data["code_verifier"] = verifier
            params.update(code_challenge=challenge, code_challenge_method="S256")
        if config.remote is not None:
            # The resource a remote server's sign-in is for (RFC 8707).
            params["resource"] = str(config.remote.get("resource") or "")
        if scopes:
            params["scope"] = " ".join(scopes)

        # Store state in Redis with TTL (thread-safe, distributed, auto-expires)
        state_key = f"{self.pending_states_key_prefix}{state}"
        await self.redis_client.setex(
            state_key,
            self.pending_states_ttl,
            json.dumps(state_data)
        )

        separator = "&" if "?" in config.auth_url else "?"
        auth_url = f"{config.auth_url}{separator}{urlencode(params)}"

        logger.info("OAuth flow initiated",
                   server_id=server_id,
                   state=state[:8],
                   principal_id=principal_id,
                   tenant_id=tenant_id,
                   remote=config.remote is not None,
                   organization=config.organization is not None)

        return auth_url, state
    
    async def complete_oauth(
        self,
        server_id: Optional[str],
        code: str,
        state: str,
        issuer: Optional[str] = None,
        *,
        binder: Optional[str] = None,
        confirmed_by: Optional[Tuple[str, str]] = None,
        callback_tenant: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """
        Complete OAuth flow by exchanging code for tokens.

        Args:
            server_id: MCP server identifier; None reads it from the state
                (the callback every remote server returns to)
            code: Authorization code from provider
            state: State parameter for CSRF validation; it holds the
                redirect URI ``initiate_oauth`` sent, which the exchange
                repeats
            issuer: The ``iss`` the authorization server returned (RFC 9207),
                checked against a remote server's issuer when given
            binder: The browser's binder cookie for this state; the code is
                exchanged when it matches the state's ``binder_hash``
            confirmed_by: (principal, tenant) of the person signed in to Motet
                who confirmed the sign-in, where the browser held no binder; it
                must be the one who started it
            callback_tenant: The organization the callback's address names (an
                organization's own sign-in returns to its organization's path);
                it must be the state's

        Raises:
            SignInNotConfirmed: no binder and no confirmation; the state is kept
            SignInWrongPerson: confirmed by someone else; the state is kept
            SignInChanged: the service changed since the sign-in started

        Returns:
            Tuple of (tokens, state_data) where:
            - tokens: Token dictionary with access_token, refresh_token, etc.
            - state_data: Original state data including principal_id and tenant_id
        """
        # Validate state from Redis (atomic get-and-delete prevents replay attacks)
        state_key = f"{self.pending_states_key_prefix}{state}"
        state_json = await self.redis_client.get(state_key)
        
        if not state_json:
            raise ValueError("Invalid or expired state parameter")
        
        # Parse state data
        try:
            state_data = json.loads(state_json)
        except (json.JSONDecodeError, TypeError) as e:
            logger.error("Failed to parse OAuth state data",
                        state=state[:8],
                        error=str(e))
            raise ValueError("Invalid state data format")
        
        # Verify server_id matches
        if server_id is not None and state_data.get("server_id") != server_id:
            raise ValueError("Server ID mismatch")
        server_id = str(state_data.get("server_id") or "")
        started_tenant = normalize_tenant_id(state_data.get("tenant_id"))
        if callback_tenant is not None and normalize_tenant_id(callback_tenant) != started_tenant:
            await self.redis_client.delete(state_key)
            logger.warning("oauth_callback_other_organization", server_id=server_id, state_tenant=started_tenant,
                           callback_tenant=callback_tenant)
            raise SignInWords("This sign-in came back to another organization's address, so nothing was saved.")
        # Tied to the browser that started it, or to the person who started it, never to whoever opens the link.
        if not binder_matches(binder, str(state_data.get("binder_hash") or "")):
            if confirmed_by is None:
                # The issuer the provider's own redirect named is kept with the state: the confirmation posted from
                # the page cannot drop or change it (RFC 9207), whatever the page sends.
                await self._keep_callback_issuer(state_key, state_data, issuer)
                raise SignInNotConfirmed(server_id, started_tenant)
            if CALLBACK_ISSUER_FIELD in state_data:
                carried = str(state_data.get(CALLBACK_ISSUER_FIELD) or "")
                if issuer and issuer.rstrip("/") != carried.rstrip("/"):
                    # Another issuer than the redirect's, or one where the redirect named none.
                    raise SignInWords("This sign-in came back from another issuer than the one it was started with, so "
                                  "nothing was saved. Sign in again.")
                issuer = carried or None
            who = (str(confirmed_by[0] or "").strip(), normalize_tenant_id(confirmed_by[1]))
            if who != (str(state_data.get("principal_id") or "").strip(), started_tenant):
                logger.warning("oauth_callback_confirmed_by_another", server_id=server_id, tenant_id=started_tenant)
                raise SignInWrongPerson()
        
        # Atomic delete (prevents replay attacks - state can only be used once)
        deleted = await self.redis_client.delete(state_key)
        if not deleted:
            # State was already deleted (race condition or replay attack)
            logger.warning("OAuth state already used or expired",
                          state=state[:8],
                          server_id=server_id)
            raise ValueError("State already used or expired")
        
        config = self.oauth_config_for(server_id, state_data.get("tenant_id"))
        if not config:
            raise ValueError(f"No OAuth sign-in is set up for {server_id}")
        redirect_uri = str(state_data.get("redirect_uri") or "")
        if not redirect_uri:
            raise ValueError("OAuth state missing redirect_uri")
        if (config.organization is not None) != (callback_tenant is not None) or (
                config.organization is not None and normalize_tenant_id(callback_tenant) != started_tenant):
            # An organization's own sign-in returns only to its organization's address, and nothing else does.
            raise SignInWords("This sign-in came back to another address than its own, so nothing was saved.")
        stamp = await self._refuse_changed_sign_in(server_id, state_data, config)

        from motet.core.mcp import remote_oauth

        data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri}
        if config.remote is not None:
            expected = str(config.remote.get("issuer") or "").rstrip("/")
            if issuer and issuer.rstrip("/") != expected:
                raise SignInWords("This sign-in came back from another issuer than the one it was started with, so "
                                  "nothing was saved. Sign in again.")
        if config.pkce:
            data["code_verifier"] = str(state_data.get("code_verifier") or "")
        status, tokens, text = await remote_oauth.token_request(self._token_record(config), data)
        if status != 200 or not tokens.get("access_token"):
            # GitHub answers a refused code with 200 and an ``error`` object: the detail is the provider's, for the
            # log; the person reads one sentence.
            logger.warning("oauth_token_exchange_refused", server_id=server_id, status=status,
                           provider_error=str(tokens.get("error") or "")[:100], detail=text[:500])
            raise TokenExchangeRefused(server_id, _service_title(server_id, started_tenant))
        if config.organization is not None:
            # An organization's own provider: only the fields a sign-in uses, each of a bounded size.
            tokens = {name: tokens[name] for name in OWN_SIGN_IN_TOKEN_FIELDS
                      if name in tokens and len(str(tokens[name])) <= MAX_TOKEN_FIELD}
            if not tokens.get("access_token"):
                logger.warning("oauth_token_exchange_refused", server_id=server_id, status=status,
                               provider_error="access_token_too_long", detail="")
                raise TokenExchangeRefused(server_id, _service_title(server_id, started_tenant))

        logger.info("OAuth token exchange response",
                   server_id=server_id,
                   has_access_token=bool(tokens.get("access_token")),
                   has_refresh_token=bool(tokens.get("refresh_token")),
                   token_type=tokens.get("token_type"),
                   expires_in=tokens.get("expires_in"),
                   scope_count=len(str(tokens.get("scope") or "").split()))

        # Calculate expiry
        tokens["expires_at"] = _expires_at(tokens.get("expires_in", 3600))
        tokens["scope"] = tokens.get("scope", " ".join(state_data.get("scopes") or config.scopes))
        account = await self._account_name(server_id, tokens, state_data.get("tenant_id"))
        if account:
            tokens["account"] = account

        principal_id = str(state_data.get("principal_id") or "").strip()
        tenant_id = normalize_tenant_id(state_data.get("tenant_id"))
        project_id = str(state_data.get("project_id") or "").strip() or SYSTEM_PROJECT_ID
        if not principal_id:
            raise ValueError("OAuth state missing principal_id")
        if not tenant_id:
            raise ValueError("OAuth state missing tenant_id")
        from .lockbox_services import is_organization_id

        if is_organization_id(server_id):
            # Made at the definition the sign-in started at, which the callback found unchanged: a later change to
            # where it signs in, or the service made again under its id, asks the person to sign in again
            # (``Lockbox`` and ``refresh_tokens`` read it), and its refresh token only ever goes to this address.
            tokens.update(stamp.fields(sign_in=True))
            tokens[SIGN_IN_TOKEN_URL_FIELD] = config.token_url
        
        logger.info("OAuth flow completed",
                   server_id=server_id,
                   has_refresh_token=bool(tokens.get("refresh_token")),
                   principal_id=principal_id,
                   tenant_id=tenant_id)

        # Store tokens as the commit point for successful OAuth completion (ADR-0057/ADR-0058).
        # This ensures that any caller completing the OAuth flow results in persisted credentials
        # and a single mcp.auth_updated emission from store_tokens().
        await self.store_tokens(
            server_id=server_id,
            tokens=tokens,
            principal_id=principal_id,
            tenant_id=tenant_id,
            project_id=project_id,
            emit_auth_updated_event=True,
            event_source="oauth_callback",
        )
        await self._drop_pasted_token(server_id, tenant_id, principal_id, project_id)

        return tokens, state_data

    async def _keep_callback_issuer(self, state_key: str, state_data: Dict[str, Any], issuer: Optional[str]) -> None:
        """Keep the ``iss`` the provider's redirect named on the pending state, for the confirmation that finishes it
        from another browser, or "" when it named none (so a confirmation cannot name one); the state keeps the time
        it has left. The first redirect's is kept."""
        if CALLBACK_ISSUER_FIELD in state_data:
            return
        try:
            left = int(await self.redis_client.ttl(state_key))
        except Exception as exc:
            # The time left cannot be read: the state keeps the full lifetime a sign-in has.
            logger.warning("oauth_state_ttl_unread", error=str(exc), error_type=type(exc).__name__)
            left = self.pending_states_ttl
        kept = {**state_data, CALLBACK_ISSUER_FIELD: issuer or ""}
        await self.redis_client.setex(state_key, left if 0 < left <= self.pending_states_ttl
                                      else self.pending_states_ttl, json.dumps(kept))

    async def _refuse_changed_sign_in(self, server_id: str, state_data: Dict[str, Any],
                                      config: OAuthServerConfig) -> Any:
        """The definition's stamp the sign-in started at, when its callback finds the same one now: the same
        generation and revision, token address and client. ``SignInChanged`` otherwise, for every kind of sign-in,
        so a code is never exchanged at an address, or for a client, other than the one the person was sent from.

        A state that kept none of it (one started before the stack kept it) is refused the same way.
        """
        from .lockbox_services import ServiceStamp, current_stamp, is_organization_id

        organization = is_organization_id(server_id)
        if any(name not in state_data for name in STATE_SIGN_IN_FIELDS):
            raise SignInChanged(server_id, organization=organization)
        started = ServiceStamp.exact(state_data)
        now = await asyncio.to_thread(current_stamp, server_id, config.tenant_id or state_data.get("tenant_id"))
        if (now is None or now != started or str(state_data.get("token_url") or "") != config.token_url
                or str(state_data.get("client_id") or "") != self._client_id(config)):
            logger.warning("oauth_sign_in_changed_meanwhile", server_id=server_id,
                           tenant_id=state_data.get("tenant_id"), started_revision=started.revision,
                           revision=now.revision if now is not None else None)
            raise SignInChanged(server_id, organization=organization)
        return now

    async def _drop_pasted_token(self, server_id: str, tenant_id: str, principal_id: str, project_id: str) -> None:
        """A sign-in replaces the token pasted for the same service at the same place: an entry is one kind.

        Only a service whose template takes both kinds can have one. The
        use records stay, as when a token is replaced.
        """
        from .lockbox import ALL_PROJECTS, KIND_TOKEN, get_lockbox
        from .lockbox_services import service_definition

        template = service_definition(server_id, tenant_id)
        if template is None or not template.accepts(KIND_TOKEN):
            return
        await get_lockbox().drop_token_row(server_id, tenant_id, principal_id,
                                           None if project_id == ALL_PROJECTS else project_id)
    
    async def store_tokens(
        self,
        server_id: str,
        tokens: Dict[str, Any],
        principal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
        emit_auth_updated_event: bool = False,
        event_source: str = "oauth_manager",
        needs_reconnect: bool = False,
        reconnect_reason: str = "",
    ) -> None:
        """
        Store OAuth tokens in vault.

        New tokens clear the connection's "needs reconnect" mark (the row's
        ``_needs_reauth`` and the organization's index); ``needs_reconnect``
        stores the same tokens with the mark set instead, for
        ``reconnect_reason`` (``connection_health.REASON_*``). This and
        ``delete_tokens`` are the only writers of the mark.
        
        Args:
            server_id: MCP server identifier
            tokens: Token dictionary to store
            principal_id: Principal ID for per-user credentials
            tenant_id: Tenant ID for multi-tenant credential isolation
            project_id: Project ID for per-project credential isolation
            emit_auth_updated_event: If True, emit mcp.auth_updated after storing
            event_source: Event source identifier for emitted auth events
        """
        from ..security.vault_service import CredentialScope

        principal_id = (principal_id or "").strip()
        tenant_id = normalize_tenant_id(tenant_id)
        project_id = (project_id or "").strip() or SYSTEM_PROJECT_ID
        if not principal_id:
            raise ValueError("principal_id is required for store_tokens")
        if not tenant_id:
            raise ValueError("tenant_id is required for store_tokens")
        
        # Build context with principal/tenant/project for proper credential scoping
        context = self._get_context_for_principal(principal_id, tenant_id, project_id)
        
        # The user key: the only key tokens are stored at.
        credential_key = _make_oauth_tokens_key(server_id, tenant_id, project_id, principal_id)
        
        # Principal-scoped credential for authenticated/synthetic principal flows.
        scope = CredentialScope.PRINCIPAL
        
        # New tokens clear the reconnect mark; a validation that failed stores it.
        tokens_to_store = tokens.copy()
        tokens_to_store.pop("_needs_reauth", None)
        if needs_reconnect:
            tokens_to_store["_needs_reauth"] = True
        # The sign-in's revision (``lockbox_revisions``): new with new tokens, kept when the same tokens
        # are stored again with the mark. Random, never derived from a token.
        from . import lockbox_revisions

        if not (needs_reconnect and tokens_to_store.get("_revision")):
            tokens_to_store["_revision"] = lockbox_revisions.new_revision()
        
        # Store tokens
        self.vault_client.store_credential(
            credential_key=credential_key,
            credential_data=tokens_to_store,
            context=context,
            scope=scope,
        )
        
        logger.info("OAuth tokens stored in vault",
                   server_id=server_id,
                   credential_key=credential_key,
                   principal_id=principal_id,
                   tenant_id=tenant_id,
                   project_id=project_id,
                   scope=scope.value,
                   has_access_token=bool(tokens_to_store.get("access_token")),
                   needs_reconnect=needs_reconnect)
        from . import connection_health

        if needs_reconnect:
            connection_health.mark_needs_reconnect(
                tenant_id, server_id, project_id, principal_id,
                reason=reconnect_reason or connection_health.REASON_VALIDATION_FAILED)
        else:
            connection_health.clear(tenant_id, server_id, project_id, principal_id)

        # Emit mcp.auth_updated for system notification when requested (ADR-0057).
        # This is the "commit point" for OAuth tokens; callers decide when an update
        # should notify the rest of the system (e.g., OAuth callback, not token validation flags).
        if emit_auth_updated_event:
            try:
                from ..workers.events import global_bus
                from ..workers.observers import EventPriority

                scopes = tokens_to_store.get("scope", "")
                if isinstance(scopes, str):
                    scopes_list = scopes.split() if scopes else []
                else:
                    scopes_list = []

                global_bus.publish({
                    "kind": "mcp.auth_updated",
                    "source": event_source,
                    "priority": EventPriority.HIGH.value,
                    "data": {
                        "service_id": server_id,
                        "principal_id": principal_id,
                        "tenant_id": tenant_id,
                        "project_id": project_id,
                        "status": "authorized",
                        "scopes": scopes_list,
                        "expires_at": tokens_to_store.get("expires_at"),
                    }
                })
                logger.info(
                    "Emitted mcp.auth_updated event",
                    server_id=server_id,
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    source=event_source,
                )
            except Exception as event_error:
                logger.warning(
                    "Failed to emit mcp.auth_updated event",
                    server_id=server_id,
                    error=str(event_error),
                    exc_info=True,
                )
    
    def read_tokens(
        self,
        server_id: str,
        principal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Get one user's OAuth tokens from vault (a blocking read; ``get_tokens`` is its coroutine form).

        Reads exactly the user key
        ``oauth:tokens:{server_id}:{tenant_id}:{project_id}:{principal_id}``
        (empty project means ``default``). Nothing broader is consulted, so a
        token stored for one principal is never returned for another.

        Args:
            server_id: MCP server identifier
            principal_id: The user whose tokens to read
            tenant_id: The user's tenant
            project_id: Project the tokens belong to

        Returns:
            Token dictionary if found; None if not found or when no tenant or
            principal is given

        Raises:
            VaultUnavailable: the vault could not be read
        """
        credential_key = oauth_tokens_key(server_id, tenant_id, project_id, principal_id)
        log_project_id = (project_id or "").strip() or SYSTEM_PROJECT_ID
        if credential_key is None:
            logger.warning("OAuth token lookup without a user",
                           server_id=server_id,
                           has_principal=bool((principal_id or "").strip()),
                           has_tenant=bool(normalize_tenant_id(tenant_id)))
            return None

        context = self._get_context_for_principal(principal_id, tenant_id, project_id)
        tokens = self.vault_client.get_credential(
            credential_key=credential_key,
            context=context
        )
        if tokens:
            logger.info("OAuth tokens found",
                        server_id=server_id,
                        credential_key=credential_key,
                        principal_id=principal_id,
                        tenant_id=tenant_id,
                        project_id=log_project_id,
                        has_access_token=bool(tokens.get("access_token")))
            return tokens

        logger.info("OAuth tokens not found",
                    server_id=server_id,
                    credential_key=credential_key,
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                    project_id=log_project_id)
        return None
    
    async def get_tokens(
        self,
        server_id: str,
        principal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """One user's OAuth tokens (``read_tokens``): None when absent, ``VaultUnavailable`` when unreadable."""
        return self.read_tokens(server_id, principal_id, tenant_id, project_id)

    async def revoke_credentials(
        self,
        server_id: str,
        principal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
        revoke_at_provider: bool = False
    ) -> Dict[str, Any]:
        """
        Revoke OAuth credentials (shared method for API and tools).
        
        This method:
        1. Deletes tokens from vault
        2. Optionally revokes at OAuth provider
        3. Emits mcp.auth_revoked event for system notification
        
        Args:
            server_id: MCP server identifier
            principal_id: Principal ID for per-user credentials
            tenant_id: Tenant ID for multi-tenant credential isolation
            revoke_at_provider: If True, also revokes token at OAuth provider
            
        Returns:
            Dict with:
            - success: bool - Whether revocation succeeded
            - provider_revoked: bool - Whether provider revocation succeeded (if attempted)
            - message: str - Human-readable message
        """
        from ..workers.events import global_bus
        from ..workers.observers import EventPriority
        
        # Check if credentials exist first (use get_tokens, not get_oauth_status)
        # We want to delete tokens even if they're expired/invalid
        tokens = await self.get_tokens(server_id, principal_id, tenant_id, project_id)
        if not tokens:
            return {
                "success": False,
                "provider_revoked": False,
                "message": f"No OAuth credentials found for {server_id}"
            }
        
        # Delete tokens from vault
        deleted = await self.delete_tokens(server_id, principal_id, tenant_id, project_id)
        
        if not deleted:
            return {
                "success": False,
                "provider_revoked": False,
                "message": f"Failed to delete OAuth tokens for {server_id}"
            }
        
        # Optionally revoke at provider
        provider_revoked = False
        if revoke_at_provider and tokens:
            try:
                provider_revoked = await self._revoke_at_provider(server_id, tokens, tenant_id)
                logger.info("Token revoked at OAuth provider",
                           server_id=server_id)
            except Exception as e:
                logger.warning("Failed to revoke token at provider (local deletion succeeded)",
                             server_id=server_id,
                             error=str(e))
        
        # Emit mcp.auth_revoked event for system notification
        event_principal_id = (principal_id or "").strip() or SYSTEM_PRINCIPAL_ID
        event_tenant_id = normalize_tenant_id(tenant_id) or SYSTEM_TENANT_ID
        event_project_id = (project_id or "").strip() or SYSTEM_PROJECT_ID
        try:
            global_bus.publish({
                "kind": "mcp.auth_revoked",
                "source": "oauth_manager",
                "priority": EventPriority.HIGH.value,
                "data": {
                    "service_id": server_id,
                    "principal_id": event_principal_id,
                    "tenant_id": event_tenant_id,
                    "project_id": event_project_id,
                    "revoked_at_provider": provider_revoked
                }
            })
            logger.info("Emitted mcp.auth_revoked event",
                       server_id=server_id,
                       principal_id=event_principal_id,
                       tenant_id=event_tenant_id,
                       project_id=event_project_id)
        except Exception as event_error:
            logger.warning("Failed to emit mcp.auth_revoked event",
                         server_id=server_id,
                         error=str(event_error),
                         exc_info=True)
        
        message = f"OAuth credentials for {server_id} revoked successfully"
        if revoke_at_provider:
            if provider_revoked:
                message += " (also revoked at provider)"
            else:
                message += " (local only - provider revocation failed)"
        
        logger.info("OAuth credentials revoked",
                   server_id=server_id,
                   principal_id=event_principal_id,
                   tenant_id=event_tenant_id,
                   project_id=event_project_id,
                   revoked_at_provider=provider_revoked)
        
        return {
            "success": True,
            "provider_revoked": provider_revoked,
            "message": message
        }
    
    async def _revoke_at_provider(self, server_id: str, tokens: Dict[str, Any],
                                  tenant_id: Optional[str] = None) -> bool:
        """
        Revoke a token at the provider's revocation endpoint (RFC 7009): the
        refresh token, else the access token. True when the provider was
        asked and accepted; False when it names no endpoint or refuses.

        Args:
            server_id: MCP server identifier
            tokens: The token row being revoked
            tenant_id: The tokens' tenant, whose remote server it may be
        """
        from motet.core.mcp import remote_oauth

        config = self.oauth_config_for(server_id, tenant_id)
        if config is None or not (config.remote or {}).get("revocation_endpoint", config.revoke_url):
            logger.info("No revocation endpoint for provider", server_id=server_id)
            return False
        if await self._made_elsewhere(server_id, tokens, tenant_id, config):
            # Made at another definition: its tokens never go to an address the organization named since.
            logger.info("oauth_revoke_skipped_service_changed", server_id=server_id, tenant_id=tenant_id)
            return False
        refresh = str(tokens.get("refresh_token") or "")
        token, hint = (refresh, "refresh_token") if refresh else (str(tokens.get("access_token") or ""), "access_token")
        return await remote_oauth.revoke_token(self._token_record(config), token, hint)

    async def _made_elsewhere(self, server_id: str, tokens: Dict[str, Any], tenant_id: Optional[str],
                              config: Any = None) -> bool:
        """Whether a sign-in of an organization's service was made at another definition than its service's now
        (``lockbox_services.changed_since``), or with another token address: nothing of it is sent anywhere then.
        False for a platform service. ``config`` is the sign-in's (``oauth_config_for``), read here when not given."""
        from .lockbox_services import changed_since, current_stamp, is_organization_id

        if not is_organization_id(server_id):
            return False
        if config is None:
            config = self.oauth_config_for(server_id, tenant_id)
        current = await asyncio.to_thread(current_stamp, server_id, tenant_id)
        if changed_since(tokens, current, sign_in=True):
            return True
        made_at = str(tokens.get(SIGN_IN_TOKEN_URL_FIELD) or "")
        return not made_at or config is None or made_at != config.token_url

    async def delete_tokens(
        self,
        server_id: str,
        principal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None
    ) -> bool:
        """
        Delete OAuth tokens from vault (low-level method).
        
        This is the core deletion logic. For full revocation with events,
        use revoke_credentials() instead.
        
        Deletes the user key that get_tokens and store_tokens use; nothing
        broader.
        
        Args:
            server_id: MCP server identifier
            principal_id: The user whose tokens to delete
            tenant_id: The user's tenant
            project_id: Project the tokens belong to
            
        Returns:
            True if tokens were deleted; False if not found or when no tenant
            or principal is given
        """
        credential_key = oauth_tokens_key(server_id, tenant_id, project_id, principal_id)
        if credential_key is None:
            logger.warning("OAuth token delete without a user", server_id=server_id)
            return False
        context = self._get_context_for_principal(principal_id, tenant_id, project_id)
        
        try:
            success = self.vault_client.delete_credential(
                credential_key=credential_key,
                context=context
            )
            
            logger.info("OAuth tokens deleted from vault",
                       server_id=server_id,
                       credential_key=credential_key,
                       principal_id=(principal_id or "").strip() or SYSTEM_PRINCIPAL_ID,
                       tenant_id=normalize_tenant_id(tenant_id) or SYSTEM_TENANT_ID,
                       project_id=(project_id or "").strip() or SYSTEM_PROJECT_ID,
                       success=success)
            from . import connection_health

            connection_health.clear(tenant_id, server_id, project_id, principal_id)
            return success
        except Exception as e:
            logger.error("Failed to delete OAuth tokens",
                        server_id=server_id,
                        credential_key=credential_key,
                        error=str(e))
            return False
    
    async def _test_token_validity(
        self,
        server_id: str,
        tokens: Dict[str, Any],
        tenant_id: Optional[str] = None,
    ) -> tuple[bool, Optional[Dict[str, Any]]]:
        """
        Whether the provider still takes the access token: (valid, its token info).

        A service whose template's ``sign_in`` names a ``tokeninfo_url`` is asked
        there, the token sent as the form's ``access_token`` (never in the
        URL) through ``mcp.remote_oauth.post_form``. Any other server is
        valid unless the row carries the reconnect mark (``_needs_reauth``).

        Args:
            server_id: MCP server identifier
            tokens: Token dictionary with access_token

        Returns:
            Tuple of (is_valid, token_info) where token_info holds the scopes and expiry the provider reported

        Raises:
            TokenValidationUnavailable: the token check could not be reached,
                answered 5xx, or answered something that is not a JSON object
        """
        from motet.core.mcp import remote_oauth

        found = _template_sign_in(server_id, tenant_id)
        tokeninfo_url = found.tokeninfo_url if found is not None else ""
        if not tokeninfo_url and found is not None:
            checked = await self._template_check(server_id, tokens, tenant_id)
            if checked is not None:
                return checked
        if not tokeninfo_url:
            return not tokens.get("_needs_reauth", False), None
        access_token = str(tokens.get("access_token") or "")
        if not access_token:
            logger.warning("No access_token in tokens for validation", server_id=server_id)
            return False, None
        try:
            status, raw = await remote_oauth.post_form(tokeninfo_url, {"access_token": access_token},
                                                       {"Accept": "application/json"})
        except Exception as e:
            # The provider unreachable: no verdict on the token, so nothing is marked.
            logger.error("Token validation error", server_id=server_id, tokeninfo_url=tokeninfo_url,
                         error=str(e), error_type=type(e).__name__, exc_info=True)
            raise TokenValidationUnavailable(server_id, f"{type(e).__name__}: {e}") from e
        if status >= 500:
            logger.error("token_validation_provider_error", server_id=server_id, status=status)
            raise TokenValidationUnavailable(server_id, f"HTTP {status} from the token check")
        if status != 200:
            # The provider answered and rejected the token.
            logger.warning("Token validation failed", server_id=server_id, status=status,
                           error_response=raw[:200].decode("utf-8", "replace"))
            return False, None
        try:
            token_info = json.loads(raw)
        except ValueError as e:
            token_info = None
            logger.error("token_validation_answer_not_json", server_id=server_id, error=str(e))
        if not isinstance(token_info, dict):
            raise TokenValidationUnavailable(server_id, "the token check answered no JSON object")
        logger.info("Token validation successful", server_id=server_id,
                    scope_count=len(str(token_info.get("scope") or "").split()),
                    expires_in=token_info.get("expires_in"))
        return True, token_info

    async def _template_check(self, server_id: str, tokens: Dict[str, Any],
                              tenant_id: Optional[str] = None) -> Optional[Tuple[bool, Optional[Dict[str, Any]]]]:
        """The service template's own check (``lockbox.run_check``) on a sign-in's access token, for a template
        whose sign-in names no ``tokeninfo_url``: (valid, {"account": ...}). None when the template has no check.

        200 is valid and names the account, 401 is rejected, anything else
        raises ``TokenValidationUnavailable``. The token goes in the header
        the check names, never in a URL or a log line.
        """
        from .lockbox import CHECK_OK, CHECK_REFUSED, run_check
        from .lockbox_services import service_definition

        found = service_definition(server_id, tenant_id)
        template = found.template if found is not None else None
        if template is None or template.check is None:
            return None
        access_token = str(tokens.get("access_token") or "")
        if not access_token:
            return False, None
        result = await run_check(template, access_token)
        if result.outcome == CHECK_OK:
            return True, {"account": result.account}
        if result.outcome == CHECK_REFUSED:
            logger.warning("Token validation failed", server_id=server_id, status=result.status)
            return False, None
        raise TokenValidationUnavailable(server_id, result.detail or "the check gave no verdict")

    async def _account_name(self, server_id: str, tokens: Dict[str, Any], tenant_id: Optional[str] = None) -> str:
        """The account a new sign-in acts as, where the provider's token check names one (its ``email``, or the
        account the template's check names); else "".

        Never raises: a check that cannot be made, or names no account,
        leaves the sign-in with none.
        """
        try:
            _valid, token_info = await self._test_token_validity(server_id, tokens, tenant_id)
        except Exception as exc:
            logger.warning("oauth_account_name_unavailable", server_id=server_id, error=str(exc)[:200],
                           error_type=type(exc).__name__)
            return ""
        info = token_info or {}
        return str(info.get("email") or info.get("account") or "").strip()[:200]

    async def get_oauth_status(
        self,
        server_id: str,
        principal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        A sign-in's status, checked with its provider.

        A token that is due (``refresh_due``) is refreshed first, so an
        access token that ran out is not taken for a dead sign-in. The
        provider's token check is then asked about the token in hand, and
        a token it rejects marks the sign-in as needing reconnect. A
        refresh the provider refuses marks it too; a refresh or a check
        that gives no verdict raises ``TokenValidationUnavailable`` and
        marks nothing. A sign-in already marked is not refreshed here.
        
        Args:
            server_id: MCP server identifier
            principal_id: Principal ID for per-user credentials
            tenant_id: Tenant ID for multi-tenant credential isolation
        
        Returns:
            Status dictionary with authentication info
        """
        # The same user key store_tokens writes
        tokens = await self.get_tokens(server_id, principal_id, tenant_id, project_id)
        
        if not tokens:
            return {
                "configured": False,
                "authenticated": False,
                "server_id": server_id,
                "principal_id": (principal_id or "").strip() or SYSTEM_PRINCIPAL_ID,
                "tenant_id": normalize_tenant_id(tenant_id) or SYSTEM_TENANT_ID,
                "project_id": (project_id or "").strip() or SYSTEM_PROJECT_ID,
            }
        
        if await self._made_elsewhere(server_id, tokens, tenant_id):
            # The organization changed where its service signs in since: the provider is not asked about it, and
            # the person signs in again (``Lockbox`` reads it as ``organization_changed_service``).
            return {
                "configured": True, "authenticated": False, "needs_reauth": True,
                "has_refresh_token": bool(tokens.get("refresh_token")), "expires_at": tokens.get("expires_at"),
                "is_expired": None, "expires_in_seconds": None, "scopes": recorded_scopes(tokens),
                "validated": False, "server_id": server_id,
                "principal_id": (principal_id or "").strip() or SYSTEM_PRINCIPAL_ID,
                "tenant_id": normalize_tenant_id(tenant_id) or SYSTEM_TENANT_ID,
                "project_id": (project_id or "").strip() or SYSTEM_PROJECT_ID,
            }

        if refresh_due(tokens) and not tokens.get("_needs_reauth"):
            # An access token that ran out is not a dead sign-in: refresh it first, and ask about the new one.
            tokens = await self._refreshed_for_status(server_id, principal_id, tenant_id, project_id)

        expires_at = tokens.get("expires_at")
        if expires_at:
            expires_at_dt = datetime.fromisoformat(expires_at)
            is_expired = datetime.utcnow() > expires_at_dt
            expires_in_seconds = (expires_at_dt - datetime.utcnow()).total_seconds()
        else:
            is_expired = None
            expires_in_seconds = None
        
        # ACTIVE VALIDATION: Test tokens with real API call
        is_valid, token_info = await self._test_token_validity(server_id, tokens, tenant_id)
        
        # If tokens are invalid, mark them as needing reauth
        if not is_valid and not tokens.get("_needs_reauth"):
            logger.warning("Token validation failed - marking as needing reauth",
                         server_id=server_id,
                         principal_id=(principal_id or "").strip() or SYSTEM_PRINCIPAL_ID,
                         tenant_id=normalize_tenant_id(tenant_id) or SYSTEM_TENANT_ID,
                         project_id=(project_id or "").strip() or SYSTEM_PROJECT_ID)
            
            # Store the same tokens with the reconnect mark (the row and the organization's index).
            await self.store_tokens(
                server_id=server_id,
                tokens=tokens,
                principal_id=principal_id,
                tenant_id=tenant_id,
                project_id=project_id,
                needs_reconnect=True,
            )
            
            logger.info("Marked tokens as needing reauth",
                       server_id=server_id,
                       principal_id=(principal_id or "").strip() or SYSTEM_PRINCIPAL_ID,
                       tenant_id=normalize_tenant_id(tenant_id) or SYSTEM_TENANT_ID,
                       project_id=(project_id or "").strip() or SYSTEM_PROJECT_ID)
        
        authenticated = is_valid
        needs_reauth = not is_valid
        
        # Use validated scopes from tokeninfo if available, otherwise fall back to stored scopes
        if token_info and "scope" in token_info:
            validated_scopes = token_info["scope"].split()
        else:
            validated_scopes = tokens.get("scope", "").split()
        
        # If we have tokeninfo, use its expiry information
        if token_info and "expires_in" in token_info:
            expires_in_seconds = int(token_info["expires_in"])
            is_expired = False
        
        return {
            "configured": True,
            "authenticated": authenticated,
            "needs_reauth": needs_reauth,
            "has_refresh_token": bool(tokens.get("refresh_token")),
            "expires_at": expires_at,
            "is_expired": is_expired,
            "expires_in_seconds": expires_in_seconds,
            "scopes": validated_scopes,
            "validated": token_info is not None,  # New field to indicate if scopes are validated
            "server_id": server_id,
            "principal_id": (principal_id or "").strip() or SYSTEM_PRINCIPAL_ID,
            "tenant_id": normalize_tenant_id(tenant_id) or SYSTEM_TENANT_ID,
            "project_id": (project_id or "").strip() or SYSTEM_PROJECT_ID,
        }
    
    async def _refreshed_for_status(self, server_id: str, principal_id: Optional[str], tenant_id: Optional[str],
                                    project_id: Optional[str]) -> Dict[str, Any]:
        """A due sign-in's tokens for the status check: the refreshed ones, or the stored row a refused refresh
        marked.

        A refresh the provider refuses marks the sign-in (``refresh_tokens``)
        and the marked row comes back, so the check answers that it needs
        reconnecting. A refresh that gives no verdict (the provider cannot be
        reached, or answers 5xx) raises ``TokenValidationUnavailable``: the
        stale token is never shown to the provider's check, which would
        reject it and mark a sign-in that may be fine.
        """
        from .record_errors import VaultUnavailable

        try:
            return await self.refresh_tokens(server_id, principal_id, tenant_id, project_id, only_if_due=True)
        except VaultUnavailable:
            raise  # the vault could not be read: an outage, never a verdict on the sign-in
        except Exception as exc:
            stored = await self.get_tokens(server_id, principal_id, tenant_id, project_id)
            if stored and stored.get("_needs_reauth"):
                return stored
            logger.warning("sign_in_refresh_gave_no_verdict", server_id=server_id, tenant_id=tenant_id,
                           principal_id=principal_id, error_type=type(exc).__name__)
            raise TokenValidationUnavailable(server_id, f"refresh gave no verdict: {type(exc).__name__}") from exc

    async def refresh_tokens(
        self,
        server_id: str,
        principal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
        emit_auth_updated: bool = True,
        only_if_due: bool = False,
    ) -> Dict[str, Any]:
        """
        Refresh OAuth tokens.

        One refresh of a sign-in runs at a time (``_take_refresh_lock``): a
        provider whose refresh token is single use (GitHub's) refuses the
        second spend of it. A refusal after another caller stored new tokens
        answers those tokens and marks nothing.
        
        Args:
            server_id: MCP server identifier
            principal_id: Principal ID for per-user credentials
            tenant_id: Tenant ID for multi-tenant credential isolation
            project_id: Project ID for per-project credential isolation
            emit_auth_updated: Announce the new tokens (``mcp.auth_updated``).
                False for the refresh made as the principal's instance
                starts, which starts with the new token itself.
            only_if_due: Answer the stored tokens when they are not
                ``refresh_due`` once the lock is held (another caller
                refreshed them meanwhile)
        
        Returns:
            Refreshed token dictionary
        """
        lock_key = self._refresh_lock_key(server_id, principal_id, tenant_id, project_id)
        held = await self._take_refresh_lock(lock_key)
        try:
            return await self._refresh_held(server_id, principal_id, tenant_id, project_id,
                                            emit_auth_updated=emit_auth_updated, only_if_due=only_if_due)
        finally:
            if held:
                await self._release_refresh_lock(lock_key, held)

    async def _refresh_held(self, server_id: str, principal_id: Optional[str], tenant_id: Optional[str],
                            project_id: Optional[str], *, emit_auth_updated: bool,
                            only_if_due: bool) -> Dict[str, Any]:
        """``refresh_tokens``'s body, run while this caller holds the sign-in's refresh lock."""
        # The same user key store_tokens writes
        tokens = await self.get_tokens(server_id, principal_id, tenant_id, project_id)

        if not tokens or not tokens.get("refresh_token"):
            raise ValueError(f"No refresh token available for {server_id}")
        if only_if_due and not refresh_due(tokens):
            # Another caller refreshed it while this one waited for the lock.
            return tokens

        config = self.oauth_config_for(server_id, tenant_id)
        if not config:
            raise ValueError(f"No OAuth sign-in is set up for {server_id}")
        from .lockbox_services import (
            REASON_SERVICE_CHANGED,
            SIGN_IN_GENERATION_FIELD,
            SIGN_IN_REVISION_FIELD,
            changed_since,
            current_stamp,
            is_organization_id,
        )

        if is_organization_id(server_id):
            current = await asyncio.to_thread(current_stamp, server_id, tenant_id)
            made_at = str(tokens.get(SIGN_IN_TOKEN_URL_FIELD) or "")
            if changed_since(tokens, current, sign_in=True) or not made_at or made_at != getattr(config, "token_url", ""):
                # The organization changed where its service signs in since this sign-in was made: its refresh token
                # is never sent to the new token address. The person signs in again.
                await self.store_tokens(server_id=server_id, tokens=tokens, principal_id=principal_id,
                                        tenant_id=tenant_id, project_id=project_id, needs_reconnect=True,
                                        reconnect_reason=REASON_SERVICE_CHANGED)
                raise ValueError(f"Token refresh refused: the organization changed where {server_id} signs in")

        from motet.core.mcp import remote_oauth

        status, new_tokens, text = await remote_oauth.token_request(
            self._token_record(config), {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]})
        # A provider may answer a refused grant with 200 and an ``error`` (GitHub's ``bad_refresh_token``).
        refused = 400 <= status < 500 or (status == 200 and bool(new_tokens.get("error")))
        if status != 200 or refused or not new_tokens.get("access_token"):
            if refused:
                stored = await self.get_tokens(server_id, principal_id, tenant_id, project_id)
                if stored and stored.get("refresh_token") != tokens["refresh_token"] and stored.get("access_token"):
                    # A single-use refresh token another caller already spent: its new tokens stand.
                    logger.info("oauth_refresh_already_done", server_id=server_id, tenant_id=tenant_id,
                                principal_id=principal_id)
                    return stored
                # The provider refused the grant (invalid_grant, revoked): the person signs in again.
                from .connection_health import REASON_REFRESH_REFUSED

                await self.store_tokens(server_id=server_id, tokens=tokens, principal_id=principal_id,
                                        tenant_id=tenant_id, project_id=project_id, needs_reconnect=True,
                                        reconnect_reason=REASON_REFRESH_REFUSED)
            error = str(new_tokens.get("error") or "") if isinstance(new_tokens, dict) else ""
            raise ValueError(f"Token refresh failed: {error or text[:500]}")

        # Update tokens (preserve fields not returned)
        if "refresh_token" not in new_tokens:
            new_tokens["refresh_token"] = tokens["refresh_token"]
        new_tokens.setdefault("scope", tokens.get("scope", ""))
        if tokens.get("account"):
            new_tokens.setdefault("account", tokens["account"])
        if getattr(config, "organization", None) is not None:
            new_tokens = {name: new_tokens[name] for name in OWN_SIGN_IN_TOKEN_FIELDS
                          if name in new_tokens and len(str(new_tokens[name])) <= MAX_TOKEN_FIELD}
            if not new_tokens.get("access_token"):
                raise ValueError("Token refresh failed: the access token is too long")
            if "refresh_token" not in new_tokens:
                new_tokens["refresh_token"] = tokens["refresh_token"]
            new_tokens.setdefault("scope", tokens.get("scope", ""))
            if tokens.get("account"):
                new_tokens.setdefault("account", tokens["account"])
        for field_name in (SIGN_IN_GENERATION_FIELD, SIGN_IN_REVISION_FIELD, SIGN_IN_TOKEN_URL_FIELD):
            if tokens.get(field_name) is not None:
                # A refresh keeps the definition the sign-in was made at: only signing in again gives a new one.
                new_tokens[field_name] = tokens[field_name]
        
        new_tokens["expires_at"] = _expires_at(new_tokens.get("expires_in", 3600))
        
        # Store updated tokens with same principal/tenant/project scoping.
        # This is a real credential update (access token rotation), so emit mcp.auth_updated
        # to trigger instance refresh/restart (ADR-0057).
        await self.store_tokens(
            server_id=server_id,
            tokens=new_tokens,
            principal_id=principal_id,
            tenant_id=tenant_id,
            project_id=project_id,
            emit_auth_updated_event=emit_auth_updated,
            event_source="oauth_refresh",
        )
        
        logger.info("OAuth tokens refreshed",
                   server_id=server_id,
                   principal_id=(principal_id or "").strip() or SYSTEM_PRINCIPAL_ID,
                   tenant_id=normalize_tenant_id(tenant_id) or SYSTEM_TENANT_ID,
                   project_id=(project_id or "").strip() or SYSTEM_PROJECT_ID)
        
        return new_tokens
    
    def sign_in_project(self, server_id: str, principal_id: Optional[str], tenant_id: Optional[str],
                        project_id: Optional[str]) -> str:
        """The project part of the sign-in ``project_id`` uses: its own when it has one, else ``_all`` when the
        person has one for every project, else ``project_id`` (no sign-in). A blocking vault read."""
        from .lockbox import ALL_PROJECTS

        project = (project_id or "").strip() or SYSTEM_PROJECT_ID
        if project == ALL_PROJECTS or self.read_tokens(server_id, principal_id, tenant_id, project):
            return project
        return ALL_PROJECTS if self.read_tokens(server_id, principal_id, tenant_id, ALL_PROJECTS) else project

    def _scopes_to_ask(self, config: OAuthServerConfig, principal_id: str, tenant_id: str, store_project: str,
                       add_scopes: Optional[Sequence[str]]) -> List[str]:
        """What a sign-in asks for, in the service's order: its whole list, or for a reconnect that adds scopes what
        the sign-in it replaces holds of that list and those scopes.

        A new token replaces the row, so asking for the added scopes alone
        would take away what the sign-in held. A sign-in that records no
        scopes gives nothing to keep, so it asks for the whole list.
        """
        added = {str(scope).strip() for scope in add_scopes or ()}
        if not added:
            return list(config.scopes)
        off_list = sorted(added - set(config.scopes))
        if off_list:
            raise ValueError(f"The {config.server_id} sign-in does not offer {', '.join(off_list)}")
        held = recorded_scopes(self.read_tokens(config.server_id, principal_id, tenant_id, store_project))
        if not held:
            return list(config.scopes)
        return [scope for scope in config.scopes if scope in held or scope in added]

    def _store_project(self, server_id: str, principal_id: str, tenant_id: str, project_id: Optional[str],
                       every_project: Optional[bool]) -> str:
        """Where a new sign-in is stored: ``_all`` for every project, else the project it is made from."""
        from .lockbox import ALL_PROJECTS

        project = (project_id or "").strip() or SYSTEM_PROJECT_ID
        if every_project is True:
            return ALL_PROJECTS
        if every_project is False:
            return project
        # Not said: a project that has its own sign-in replaces it; any other signs in for every project.
        return project if self.read_tokens(server_id, principal_id, tenant_id, project) else ALL_PROJECTS

    async def refresh_if_due(
        self,
        server_id: str,
        principal_id: Optional[str],
        tenant_id: Optional[str],
        project_id: Optional[str],
        *,
        emit_auth_updated: bool = True,
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """The user's tokens, refreshed first when ``refresh_due``: (tokens, refreshed).

        None when no token is stored. A token that is due with no refresh
        token comes back as it is. Raises ``ValueError`` when the provider
        refuses the refresh (``refresh_tokens``).
        """
        tokens = await self.get_tokens(server_id, principal_id, tenant_id, project_id)
        if not refresh_due(tokens):
            return tokens, False
        fresh = await self.refresh_tokens(server_id, principal_id, tenant_id, project_id,
                                          emit_auth_updated=emit_auth_updated, only_if_due=True)
        return fresh, True

    @staticmethod
    def _refresh_lock_key(server_id: str, principal_id: Optional[str], tenant_id: Optional[str],
                          project_id: Optional[str]) -> str:
        """The platform Valkey key that holds one sign-in's refresh while it runs."""
        project = (project_id or "").strip() or SYSTEM_PROJECT_ID
        return (f"{REFRESH_LOCK_KEY_PREFIX}{normalize_tenant_id(tenant_id)}:{server_id}:{project}:"
                f"{(principal_id or '').strip()}")

    async def _take_refresh_lock(self, key: str) -> str:
        """Hold ``key`` for one refresh, waiting up to ``REFRESH_LOCK_WAIT_SECONDS`` for another caller's; the
        value held, or "" when it could not be taken.

        A lock that cannot be taken (Valkey unreachable, or held past the
        wait) is logged and the refresh goes ahead: the refusal check after
        it keeps a spent refresh token from marking a fresh sign-in.
        """
        import asyncio

        value = secrets.token_hex(8)
        deadline = asyncio.get_running_loop().time() + REFRESH_LOCK_WAIT_SECONDS
        locks = self._lock_client()
        try:
            while True:
                if await asyncio.to_thread(locks.set, key, value, nx=True, ex=REFRESH_LOCK_TTL_SECONDS):
                    return value
                if asyncio.get_running_loop().time() >= deadline:
                    logger.warning("oauth_refresh_lock_busy", lock_key=key, waited_seconds=REFRESH_LOCK_WAIT_SECONDS)
                    return ""
                await asyncio.sleep(0.2)
        except Exception as exc:
            logger.error("oauth_refresh_lock_unavailable", lock_key=key, error=str(exc)[:200],
                         error_type=type(exc).__name__, exc_info=True)
            return ""

    def _lock_client(self) -> Any:
        """The synchronous client the refresh lock is taken with (``lock_redis``), usable from any event loop."""
        found = getattr(self, "lock_redis", None)
        if found is None:
            found = self.lock_redis = get_sync_redis_client("oauth_refresh_lock")
        return found

    async def _release_refresh_lock(self, key: str, value: str) -> None:
        """Let go of a refresh lock this caller holds (and only then)."""
        import asyncio

        locks = self._lock_client()
        try:
            if await asyncio.to_thread(locks.get, key) in (value, value.encode()):
                await asyncio.to_thread(locks.delete, key)
        except Exception as exc:
            # It expires by itself (``REFRESH_LOCK_TTL_SECONDS``).
            logger.warning("oauth_refresh_lock_release_failed", lock_key=key, error=str(exc)[:200],
                           error_type=type(exc).__name__)

    def platform_client(self, server_id: str) -> Optional[Dict[str, Any]]:
        """The platform's OAuth client for a template's sign-in (``oauth:client_credentials:<id>``, a global row read
        with the system context), or None when none with a client id is stored. Raises ``VaultUnavailable`` when the
        vault cannot say. The one reader of the client: the sign-in, its token and revocation requests, and the API's
        install link all ask here."""
        found = self.vault_client.get_credential(credential_key=_make_oauth_client_credentials_key(server_id),
                                                 context=self._get_system_context())
        return dict(found) if isinstance(found, dict) and found.get("client_id") else None

    def _required_platform_client(self, server_id: str) -> Dict[str, Any]:
        """``platform_client``, for a request that cannot be sent without it: ``ValueError`` when none is stored."""
        found = self.platform_client(server_id)
        if found is None:
            credential_key = _make_oauth_client_credentials_key(server_id)
            logger.error("OAuth client credentials not found", server_id=server_id, credential_key=credential_key)
            raise ValueError(
                f"No client credentials in vault for: {server_id}. "
                f"Expected key: {credential_key} (a global credential with an empty principal_id)"
            )
        return found

    def remote_sign_in_record(self, server_id: str, tenant_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """A tenant's remote server's sign-in record (``mcp_server:<server>:client``), or None."""
        from motet.core.mcp.remote_servers import client_credential_id

        tenant = normalize_tenant_id(tenant_id)
        if not tenant:
            return None
        context = CommandContext(task_id="oauth_manager", principal_id="", tenant_id=tenant,
                                 project_id=SYSTEM_PROJECT_ID)
        found = self.vault_client.get_credential(credential_key=client_credential_id(server_id), context=context)
        return dict(found) if isinstance(found, dict) and found.get("token_endpoint") else None

    def _sign_in_of(self, server_id: str, tenant_id: Optional[str]) -> Tuple[Any, Optional[Dict[str, Any]]]:
        """The sign-in of the service ``server_id`` names for ``tenant_id`` (its definition's ``sign_in``, None for
        none) and, for a remote MCP server's sign-in, that server's sign-in record (None for any other).

        A definition that names a remote server whose record cannot be found
        answers no sign-in: its client is the record's, never the platform's.
        """
        from motet.core.security.lockbox_services import service_definition

        found = _template_sign_in(server_id, tenant_id)
        if found is None:
            return None, None
        definition = service_definition(server_id, tenant_id)
        server = definition.mcp_server if definition is not None else ""
        if not server:
            return found, None
        record = self.remote_sign_in_record(server, tenant_id)
        if record is None:
            logger.warning("oauth_remote_sign_in_record_missing", entry=server_id, server_id=server,
                           tenant_id=tenant_id)
            return None, None
        return found, record

    def oauth_config_for(self, server_id: str, tenant_id: Optional[str]) -> Optional[OAuthServerConfig]:
        """Where ``server_id``'s sign-in goes for ``tenant_id``: its service's definition (``sign_in``: every
        address and scope, a remote server's too), with a remote MCP server's own sign-in record for its client,
        issuer and resource when it is that server's sign-in (``_sign_in_of``), or the
        organization's own client when its admin defined the sign-in (``organization``: the client's id from the
        definition; its secret is read only when a request is sent). An organization's own sign-in with no client
        id has no sign-in."""
        found, record = self._sign_in_of(server_id, tenant_id)
        if found is None:
            return None
        tenant = normalize_tenant_id(tenant_id)
        if record is not None:
            # The addresses and scopes are the definition's, the ones consent and the stamp are given for; the
            # record gives the client, the issuer and the resource.
            remote = {key: value for key, value in record.items() if key != "revocation_endpoint"}
            remote.update(authorization_endpoint=found.auth_url, token_endpoint=found.token_url,
                          scopes=list(found.scopes), **({"revocation_endpoint": found.revoke_url}
                                                        if found.revoke_url else {}))
            return OAuthServerConfig(server_id=server_id, auth_url=found.auth_url, token_url=found.token_url,
                                     scopes=list(found.scopes), remote=remote, tenant_id=tenant)
        from .lockbox_services import CLIENT_SECRET_POST, is_own_sign_in, service_definition

        organization: Optional[Dict[str, str]] = None
        if is_own_sign_in(service_definition(server_id, tenant_id)):
            if not found.client_id:
                return None
            organization = {"client_id": found.client_id, "client_auth": found.client_auth or CLIENT_SECRET_POST}
        return OAuthServerConfig(server_id=server_id, auth_url=found.auth_url, token_url=found.token_url,
                                 revoke_url=found.revoke_url, scopes=list(found.scopes),
                                 extra_params=dict(found.params), organization=organization, tenant_id=tenant)

    def redirect_uri_for(self, server_id: str, tenant_id: Optional[str], base_url: str) -> str:
        """The callback a sign-in returns to: one for every remote server, the service's own for a template's and
        an organization's own sign-in (``/api/v1/oauth/{entry}/callback``)."""
        from motet.core.mcp.remote_oauth import callback_url

        if self._sign_in_of(server_id, tenant_id)[1] is not None:
            return callback_url(base_url)
        from .lockbox_services import is_own_sign_in, service_definition

        if is_own_sign_in(service_definition(server_id, tenant_id)):
            return organization_callback_url(base_url, normalize_tenant_id(tenant_id), server_id)
        return f"{base_url.rstrip('/')}/api/v1/oauth/{server_id}/callback"

    def _token_record(self, config: OAuthServerConfig) -> Dict[str, Any]:
        """What a token or revocation request needs: a remote server's sign-in record; an organization's own
        sign-in's addresses with its client (the secret read from the organization's lockbox now, sent as its
        ``client_auth`` says); else the template's endpoints with the platform's client (sent in the form,
        ``client_secret_post``)."""
        if config.remote is not None:
            return config.remote
        if config.organization is not None:
            from .lockbox_org import get_organization_lockbox

            # Only the secret kept for this client at this token address is ever sent there.
            secret = get_organization_lockbox().sign_in_client_secret(
                config.server_id, config.tenant_id, client_id=config.organization["client_id"],
                token_url=config.token_url)
            if not secret:
                raise ValueError(f"The organization's client for {config.server_id} is not stored")
            return {"token_endpoint": config.token_url, "revocation_endpoint": config.revoke_url,
                    "client": {"client_id": config.organization["client_id"], "client_secret": secret,
                               "token_endpoint_auth_method": config.organization["client_auth"]}}
        client = self._required_platform_client(config.server_id)
        return {"token_endpoint": config.token_url, "revocation_endpoint": config.revoke_url,
                "client": {"client_id": str(client.get("client_id") or ""),
                           "client_secret": str(client.get("client_secret") or ""),
                           "token_endpoint_auth_method": "client_secret_post"}}

    def _client_id(self, config: OAuthServerConfig) -> str:
        """The id of the client a sign-in is made with: the remote server's record's, the organization's own, or the
        platform's (``platform_client``)."""
        if config.remote is not None:
            return str((config.remote.get("client") or {}).get("client_id") or "")
        if config.organization is not None:
            return str(config.organization.get("client_id") or "")
        return str(self._required_platform_client(config.server_id).get("client_id") or "")

    async def removal_revoker(self, server_id: str, tenant_id: Optional[str]) -> Optional[Any]:
        """For removing a sign-in the organization defined (its own, with its client, or a remote MCP server's)
        with its people's: a coroutine that revokes one person's tokens at the revocation address the sign-in
        names now, with its client, taken before the definition and the client go. None when the sign-in names no
        revocation address, or is the platform's.

        A sign-in made at another definition, or with another token address, is not sent: its tokens never go
        to an address the organization named after it was made.
        """
        config = self.oauth_config_for(server_id, tenant_id)
        if config is None or (config.organization is None and config.remote is None):
            return None
        address = (config.remote or {}).get("revocation_endpoint") if config.remote is not None else config.revoke_url
        if not address:
            return None
        from .lockbox_services import current_stamp

        record = await asyncio.to_thread(self._token_record, config)
        current = await asyncio.to_thread(current_stamp, server_id, tenant_id)

        async def revoke(tokens: Dict[str, Any]) -> bool:
            from motet.core.mcp import remote_oauth

            from .lockbox_services import changed_since

            made_at = str(tokens.get(SIGN_IN_TOKEN_URL_FIELD) or "")
            if changed_since(tokens, current, sign_in=True) or not made_at or made_at != getattr(config, "token_url", ""):
                return False
            refresh = str(tokens.get("refresh_token") or "")
            token, hint = ((refresh, "refresh_token") if refresh
                           else (str(tokens.get("access_token") or ""), "access_token"))
            try:
                return await remote_oauth.revoke_token(record, token, hint)
            except Exception as exc:
                logger.warning("oauth_removal_revoke_failed", server_id=server_id, tenant_id=tenant_id,
                               error_type=type(exc).__name__)
                return False

        return revoke

    def _get_context_for_principal(
        self,
        principal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None
    ) -> CommandContext:
        """
        Get command context for a specific principal/tenant/project.
        
        Args:
            principal_id: Principal ID (user ID)
            tenant_id: Tenant ID
            project_id: Project ID
            
        Returns:
            CommandContext with proper principal/tenant/project scoping
        """
        return CommandContext(
            task_id="oauth_manager",
            principal_id=principal_id or "",
            tenant_id=tenant_id or SYSTEM_TENANT_ID,
            project_id=project_id or SYSTEM_PROJECT_ID
        )
    
    def _get_system_context(self) -> CommandContext:
        """Get system context for vault operations."""
        return CommandContext(
            task_id="oauth_manager",
            principal_id="",  # Empty for global scope
            tenant_id=SYSTEM_TENANT_ID,
            project_id=SYSTEM_PROJECT_ID
        )


# Singleton instance
_oauth_manager: Optional[OAuthManager] = None


def get_oauth_manager() -> OAuthManager:
    """Get the global OAuth manager instance."""
    global _oauth_manager
    if _oauth_manager is None:
        _oauth_manager = OAuthManager()
    return _oauth_manager



# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    global _oauth_manager
    manager, _oauth_manager = _oauth_manager, None
    return manager is not None


register_snapshot_unsafe("oauth_manager", _drop_for_snapshot)
