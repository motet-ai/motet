"""
Motet - MCP Server Settings

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    The settings model of one MCP server (``MCPInstanceConfig``, with its
    ``auth`` block) and the helpers that read a server's definition: the
    one validation every definition passes (``normalize_server_config_dict``),
    the OAuth providers a tenant's installed servers name, and the tenant
    whose MCP streams a process is on. There is no replica pool: instance
    keys are identity-derived, so ``normalize_server_config_dict`` rejects
    ``auto_scaling``, ``min_instances``, ``max_instances`` and ``instances``
    other than 0 or 1.

Dependencies:
    - pydantic: the settings models
    - motet.core.mcp.protocol: scope enums
    - motet.core.mcp.remote_servers: a remote server.yaml compiled to its bridge
    - motet.core.mcp.tenant_servers: a tenant's stdio server compiled to its image

Usage:
    from motet.core.mcp.server_config import MCPInstanceConfig, normalize_server_config_dict

    cfg = MCPInstanceConfig(**normalize_server_config_dict("weather", {"command": "mcp-weather"}))
    mcp_bus_tenant()      # the tenant whose MCP keys this process reads and writes
    per_service_init_timeout_seconds()   # 240 unless MOTET_MCP_PER_SERVICE_INIT_TIMEOUT_SECONDS is set

Notes:
    - ``mcp_bus_tenant`` is a worker's assigned tenant, else
      ``MOTET_TENANT_ID``, else ``platform``.
    - ``per_service_init_timeout_seconds`` is the one reading of the
      per-server start cap, which the worker watcher's poll window uses.
    - A service with ``auth.type: oauth2`` must have ``visibility: user``:
      an OAuth token is one user's, so it runs one instance per user. Any
      other visibility is a config error.
    - A server that asks for each caller's own lockbox entry names it:
      ``auth.entry`` (the entry's id, a service's) with ``auth.from:
      person``. ``auth.type`` is ``api_key`` for an entry that is a token
      and ``oauth2`` for one that is a sign-in. It needs ``visibility:
      user``; an ``entry`` without ``from`` is a config error. A server
      that acts as the organization names ``auth.from: organization``: the
      organization's own entry (a token, ``auth.type: api_key``) and one
      instance per project (``visibility: project``), so an instance holds
      one project's entry and that project's switch. A publisher whose
      server can do both says ``from: [person, organization]`` with
      visibility ``user`` or ``project``; the installing admin chooses by
      the install's instance scope (``resolved_entry_from``: one instance
      per user acts as each person, one per project as the organization),
      and an unresolved list acts as nobody. The entry is checked against the service's definition
      (``lockbox_services.service_definition``), which must take that kind.
      A server's settings name no organization, so the check reads the
      platform's services alone: a platform id that no template defines is
      a config error, and an organization's id (``org_``) is the
      organization's, whose definition is read where the entry is used (an
      entry the organization does not define is never connected). Such a
      server reads no vault key of its own, and defines no sign-in: the
      provider, its addresses and its scopes are the definition's.
    - A remote server (``transport: remote``) is compiled by
      ``normalize_server_config_dict`` into the stdio service that runs the
      platform's bridge (``motet.core.mcp.remote_servers``); the compiled
      config keeps the server's URL in ``remote_url``. A tenant's stdio
      server (it names a ``source``) is compiled to its image, its own key
      and an idle-timeout lifecycle (``motet.core.mcp.tenant_servers``).
    - A remote server that signs in with OAuth compiles to
      ``auth: {type: oauth2, entry: org_<id>, from: person}``: its sign-in
      is the organization's definition, like every other sign-in.
    - A key the model does not define is ignored, so a stored ``server.yaml``
      with one still loads. How long an HTTP server gets to listen is the
      seat's (``MOTET_MCP_SERVER_HTTP_LISTEN_TIMEOUT``), not a server setting.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Union
import os

import structlog
from pydantic import BaseModel, ConfigDict, Field, model_validator

from motet.core.mcp.protocol import (
    CredentialScope,
    LifecycleDuration,
    StateModel,
    Visibility,
)
from motet.core.utils.env import env_int

logger = structlog.get_logger(__name__)

# Seconds an instance may sit unused before its seat is ended, and the
# shorter default for one per conversation (``idle_timeout_seconds``).
DEFAULT_INSTANCE_TIMEOUT = 3600
CONVERSATION_INSTANCE_TIMEOUT = 600


class AuthType(str, Enum):
    """Authentication types for MCP services."""

    OAUTH2 = "oauth2"
    API_KEY = "api_key"
    SERVICE_ACCOUNT = "service_account"
    NONE = "none"


# The token a discovery instance lists with when its server needs one (``auth.discovery_placeholder``).
DISCOVERY_PLACEHOLDER_TOKEN = "__MOTET_MCP_DISCOVERY_PLACEHOLDER__"


ENTRY_FROM_PERSON = "person"
ENTRY_FROM_ORGANIZATION = "organization"
ENTRY_FROM_BOTH = (ENTRY_FROM_PERSON, ENTRY_FROM_ORGANIZATION)
# The kinds of lockbox entry a server's ``auth`` takes (``lockbox_templates.KIND_*``), named here for the check.
KIND_TOKEN_NAME = "token"
KIND_SIGN_IN_NAME = "sign_in"


def entry_from_of(auth: Any) -> Any:
    """A server's ``auth.from`` as written (``person``, ``organization``, or both as a list), from its ``auth`` as a
    mapping (``from``, or ``entry_from`` once parsed) or as ``ServiceAuthConfig``; None when it says none. Every
    reader of whose entry a server reads asks here."""
    if auth is None:
        return None
    if isinstance(auth, Mapping):
        return auth.get("from") or auth.get("entry_from")
    return getattr(auth, "entry_from", None)


def is_entry_choice(entry_from: Any) -> bool:
    """Whether ``from`` says both, a person's or the organization's (``[person, organization]``): the install's
    instance scope decides which (``resolved_entry_from``)."""
    return isinstance(entry_from, (list, tuple)) and sorted(str(v) for v in entry_from) == sorted(ENTRY_FROM_BOTH)


def resolved_entry_from(entry_from: Any, visibility: Any) -> Any:
    """Whose entry a server needs once it is installed: ``from`` as written, or, for a server whose publisher says
    both (``[person, organization]``), the one its visibility gives: ``person`` for one instance per user,
    ``organization`` for one per project. Any other visibility leaves the list as it is, which acts as nobody: an
    instance shared across projects would carry one project's token into another."""
    if is_entry_choice(entry_from):
        shared = str(getattr(visibility, "value", visibility))
        if shared == "user":
            return ENTRY_FROM_PERSON
        if shared == "project":
            return ENTRY_FROM_ORGANIZATION
    return entry_from


class ServiceAuthConfig(BaseModel):
    """Authentication configuration for an MCP service."""

    type: AuthType = AuthType.NONE
    vault_credential_key: Optional[str] = None
    env_var: Optional[str] = None
    token_field: str = "access_token"
    display_name: Optional[str] = None
    description: Optional[str] = None
    # The vault keys the server reads, in order; empty: the user's tokens and the OAuth client for
    # ``oauth2``, ``vault_credential_key`` for ``api_key`` (vault_mcp_integration.credential_mapping_for).
    credential_keys: List[str] = Field(default_factory=list)
    # A publish lists the server with no user: put a placeholder token in ``env_var`` so it starts.
    discovery_placeholder: bool = False
    # The lockbox entry the server needs (a template's id), and whose: ``person`` is each caller's own.
    entry: Optional[str] = None
    # ``person``, ``organization``, or both as a list (the publisher's; resolved at install by the instance scope).
    entry_from: Optional[Union[str, List[str]]] = Field(default=None, alias="from")

    model_config = ConfigDict(populate_by_name=True)


class MCPInstanceConfig(BaseModel):
    """Configuration for a single MCP service (no replica pool)."""

    model_config = ConfigDict(populate_by_name=True)

    service_id: str
    transport: str = "stdio"
    command: str
    args: List[str] = Field(default_factory=list)
    env: Dict[str, str] = Field(default_factory=dict)
    working_dir: Optional[str] = None

    start_server: bool = False
    base_url: Optional[str] = None
    port: Optional[int] = None
    streamable_http_sse: bool = False
    # Seconds a worker waits for one tool call (None: 60); a browser or a slow API names more.
    call_timeout_seconds: Optional[int] = None

    state_model: StateModel = StateModel.STATELESS
    credential_scope: CredentialScope = CredentialScope.PROJECT
    visibility: Visibility = Visibility.PROJECT
    lifecycle_duration: LifecycleDuration = LifecycleDuration.PERMANENT
    shared_state_allowed: bool = False
    # 0 = discovery-only; omit/1 = one shared instance for non-USER services.
    instances: Optional[int] = None

    instance_timeout: int = DEFAULT_INSTANCE_TIMEOUT

    auth: Optional[ServiceAuthConfig] = None
    presentation: Optional[Dict[str, Any]] = None
    exec_image: Optional[str] = Field(
        default=None,
        description="Docker image for MCP stdio or start_server HTTP when using container backend.",
    )
    seat: Dict[str, Any] = Field(
        default_factory=dict,
        alias="x-seat",
        description="MCP server seat settings: size_class (the host's bake) and warm (default true).",
    )
    review: Optional[Dict[str, Any]] = Field(
        default=None,
        alias="x-review",
        description=(
            "The installed version's review, which every instance is held to (tool_review): the offered "
            "tools' schema shapes and text digests and the names turned off. Set from the installed "
            "version, never from server.yaml; None runs the server unheld."
        ),
    )
    bundle_publisher: str = Field(
        default="",
        description=(
            "An installed mcp bundle version's server: the registry that published it. Set by the platform, never "
            "in server.yaml. With bundle_version, its MCP server seat runs the version's own disk."
        ),
    )
    bundle_version: str = Field(
        default="",
        description="An installed mcp bundle version's server: its version. Set by the platform, never in server.yaml.",
    )
    remote_url: Optional[str] = Field(
        default=None,
        description=(
            "A remote server's URL, which its bridge connects to. Set when a remote server.yaml is compiled, never in "
            "server.yaml; a remote server's tool-list version names no image."
        ),
    )

    @model_validator(mode="after")
    def _oauth_runs_per_user(self) -> "MCPInstanceConfig":
        # An OAuth token is one user's: an instance shared by several users
        # would serve the token of whoever built or refreshed it to all of them.
        if self.auth is not None and self.auth.type == AuthType.OAUTH2 and self.visibility != Visibility.USER:
            raise ValueError(
                f"MCP service {self.service_id!r} uses auth type oauth2, which requires visibility 'user' "
                f"(one instance per user); got {self.visibility.value!r}"
            )
        return self

    @model_validator(mode="after")
    def _person_entry_is_well_formed(self) -> "MCPInstanceConfig":
        # A person's entry is one person's: the server runs one instance per user and reads no key of its own.
        auth = self.auth
        if auth is None or (auth.entry is None and auth.entry_from is None):
            return self
        name = f"MCP service {self.service_id!r}"
        whose = auth.entry_from
        if isinstance(whose, list):
            if not is_entry_choice(whose):
                raise ValueError(f"{name}: auth.from is 'person', 'organization' or both as a list; got {whose!r}")
            if auth.type != AuthType.API_KEY:
                raise ValueError(f"{name}: a server that can act as a person or as the organization takes a token "
                                 f"(auth.type 'api_key'); got {auth.type.value!r}")
            if self.visibility not in (Visibility.USER, Visibility.PROJECT):
                raise ValueError(f"{name}: a server that can act as a person or as the organization runs one instance "
                                 f"per user or per project; got visibility {self.visibility.value!r}")
            self._entry_takes(auth, KIND_TOKEN_NAME, name)
            return self
        if whose == ENTRY_FROM_ORGANIZATION:
            if not (auth.entry or "").strip():
                raise ValueError(f"{name}: auth.from 'organization' needs auth.entry, the organization's entry it reads")
            if auth.type != AuthType.API_KEY:
                raise ValueError(f"{name}: auth.from 'organization' needs auth.type 'api_key' (a token); "
                                 f"got {auth.type.value!r}")
            if self.visibility != Visibility.PROJECT:
                raise ValueError(f"{name}: auth.from 'organization' runs one instance per project (visibility "
                                 f"'project'), so each project's own entry and switch hold; got "
                                 f"{self.visibility.value!r}")
            self._entry_takes(auth, KIND_TOKEN_NAME, name)
            return self
        if whose != ENTRY_FROM_PERSON:
            raise ValueError(f"{name}: auth.from must be 'person' or 'organization' when auth.entry is set; "
                             f"got {whose!r}")
        if not (auth.entry or "").strip():
            raise ValueError(f"{name}: auth.from 'person' needs auth.entry, the lockbox entry each caller gives")
        if auth.type not in (AuthType.API_KEY, AuthType.OAUTH2):
            raise ValueError(f"{name}: auth.from 'person' needs auth.type 'api_key' (a token) or 'oauth2' "
                             f"(a sign-in); got {auth.type.value!r}")
        if self.visibility != Visibility.USER:
            raise ValueError(f"{name}: auth.from 'person' requires visibility 'user' (one instance per user); "
                             f"got {self.visibility.value!r}")
        self._entry_takes(auth, KIND_SIGN_IN_NAME if auth.type == AuthType.OAUTH2 else KIND_TOKEN_NAME, name)
        return self

    @staticmethod
    def _entry_takes(auth: "ServiceAuthConfig", kind_name: str, name: str) -> None:
        """Raise unless ``auth.entry`` is a lockbox entry id whose service's definition takes ``kind_name``."""
        from motet.core.security.lockbox_services import is_organization_id, service_definition
        from motet.core.security.lockbox_templates import KIND_SIGN_IN, KIND_TOKEN

        kind, what = (KIND_SIGN_IN, "a sign-in") if kind_name == KIND_SIGN_IN_NAME else (KIND_TOKEN, "a token")
        entry = (auth.entry or "").strip()
        if ":" in entry or any(ch.isspace() for ch in entry):
            raise ValueError(f"{name}: auth.entry {auth.entry!r} is not a lockbox entry id")
        if is_organization_id(entry):
            # The organization's own service: its definition is read, with the organization, where it is used.
            return
        found = service_definition(entry, None)
        if found is None or not found.accepts(kind):
            raise ValueError(f"{name}: auth.entry {auth.entry!r} is not a lockbox entry that takes {what}")

    def idle_timeout_seconds(self) -> int:
        """Seconds unused before an instance's seat is ended: ``instance_timeout``, or 10 minutes for one per conversation left at the default.

        A per-conversation instance holds a seat for one conversation; a
        finished conversation gives it back sooner (its warm snapshot keeps
        its state for the conversation's return).
        """
        if self.lifecycle_duration == LifecycleDuration.CONVERSATION and self.instance_timeout == DEFAULT_INSTANCE_TIMEOUT:
            return CONVERSATION_INSTANCE_TIMEOUT
        return int(self.instance_timeout)

    def warm_seat(self) -> bool:
        """Whether this service's MCP server seat hibernates warm (``x-seat: {warm: false}`` keeps it cold)."""
        return (self.seat or {}).get("warm", True) is not False


def mcp_bus_tenant() -> str:
    """The tenant whose MCP streams this process is on: a worker's assigned tenant, else ``MOTET_TENANT_ID``, else ``platform``."""
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
    from motet.core.workers.worker_assignment import assigned_product_tenant_id

    assigned = assigned_product_tenant_id()
    if assigned:
        return str(assigned)
    return (os.getenv("MOTET_TENANT_ID") or "").strip().lower() or PLATFORM_TENANT_ID


DEFAULT_PER_SERVICE_INIT_TIMEOUT_SECONDS = 240


def per_service_init_timeout_seconds() -> int:
    """Seconds one MCP service may take to start (``MOTET_MCP_PER_SERVICE_INIT_TIMEOUT_SECONDS``, default 240).

    The worker watcher's default poll window reads this.
    """
    return env_int("MOTET_MCP_PER_SERVICE_INIT_TIMEOUT_SECONDS", DEFAULT_PER_SERVICE_INIT_TIMEOUT_SECONDS)


#: What a ``server.yaml``'s ``auth`` may not define for a sign-in: these are the entry's Lockbox template's.
SIGN_IN_DEFINITION_KEYS = ("provider", "auth_url", "token_url", "revoke_url", "tokeninfo_url", "scopes")


def sign_in_definition_problems(server: Any) -> List[str]:
    """Why a ``server.yaml`` that signs in (``auth.type: oauth2``) cannot be published; [] when it can.

    A sign-in is defined once, by its service's Lockbox template. A server
    names the entry (``auth.entry`` with ``auth.from: person``) and defines
    no provider, address or scope of its own. A remote server is not read
    here: it signs in to itself, by its ``remote`` block. Publish lint calls
    this; a stored server that predates the rule still loads.
    """
    auth = server.get("auth") if isinstance(server, dict) else None
    if not isinstance(auth, dict) or str(auth.get("type") or "") != AuthType.OAUTH2.value:
        return []
    problems: List[str] = []
    if not str(auth.get("entry") or "").strip() or (auth.get("from") or auth.get("entry_from")) != ENTRY_FROM_PERSON:
        problems.append("auth.type 'oauth2' names the lockbox entry each caller signs in with (auth.entry, with "
                        "auth.from: person); the sign-in itself is the entry's lockbox template's")
    defined = [key for key in SIGN_IN_DEFINITION_KEYS if key in auth]
    if defined:
        problems.append(f"auth defines {', '.join(defined)}, which belong to the lockbox template of the entry the "
                        "server names, not to a server")
    return problems


def apply_stdio_discovery_bearer_placeholder(
    *,
    discovery_mode: bool,
    service_id: str,
    service_config: MCPInstanceConfig,
    env_vars: Dict[str, str],
) -> None:
    """A placeholder token in a discovery instance's ``auth.env_var`` when its ``auth.discovery_placeholder`` says so.

    A server that will not start without a token (one in bearer-token
    mode) lists its tools with the placeholder; a real token already in
    the environment is kept.
    """
    auth_cfg = service_config.auth
    if not discovery_mode or not auth_cfg or not auth_cfg.discovery_placeholder or not auth_cfg.env_var:
        return
    ev = auth_cfg.env_var
    raw = (env_vars.get(ev) or "").strip()
    templated = raw.startswith("${") and raw.endswith("}")
    if raw and not templated:
        return
    env_vars[ev] = DISCOVERY_PLACEHOLDER_TOKEN
    logger.info(
        "mcp_discovery_stdio_bearer_placeholder",
        service_id=service_id,
        env_var=ev,
    )


_UNSUPPORTED_POOL_KEYS = ("auto_scaling", "min_instances", "max_instances")
# Keys a stored definition may carry that no reader acts on: dropped as the definition is read.
_DROPPED_KEYS = ("x-discovery", "discovery")


def normalize_server_config_dict(service_id: str, server_conf: Dict[str, Any]) -> Dict[str, Any]:
    """Validate one MCP service entry and stamp its ``service_id``.

    Every reader of a server's definition (an installed version, a publish's
    listing, bundle lint) passes it through here.

    Raises:
        ValueError: when ``command`` is missing, a replica-pool key
            (``auto_scaling`` / ``min_instances`` / ``max_instances``) is
            present, or ``instances`` is anything other than 0 or 1.
    """
    from motet.core.mcp.remote_servers import compile_remote_service, is_remote
    from motet.core.mcp.tenant_servers import compile_tenant_server, is_tenant_stdio

    data = dict(server_conf)
    if is_remote(data):
        data = compile_remote_service(service_id, data)
    elif is_tenant_stdio(data):
        data = compile_tenant_server(service_id, data)
    data["service_id"] = service_id
    # Every server's tools are the list its version's publish stored: a definition that names another way is read without it.
    for key in _DROPPED_KEYS:
        data.pop(key, None)
    if "command" not in data:
        raise ValueError(f"MCP server config for {service_id} requires 'command'")
    pool_keys = [key for key in _UNSUPPORTED_POOL_KEYS if key in data]
    if pool_keys:
        raise ValueError(
            f"MCP server config for {service_id}: {', '.join(pool_keys)} not supported; "
            "instance keys are identity-derived, so there is no replica pool. "
            "Set instances to 0 (discovery only) or 1."
        )
    instances = data.get("instances")
    if instances is not None:
        try:
            n = int(instances)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"MCP server config for {service_id}: instances must be 0 or 1, got {instances!r}"
            ) from exc
        if n not in (0, 1):
            raise ValueError(
                f"MCP server config for {service_id}: instances must be 0 or 1, got {n}; "
                "instance keys are identity-derived, so there is no replica pool"
            )
        data["instances"] = n
    return data
