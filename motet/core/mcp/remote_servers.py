"""
Motet - Remote MCP Servers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    A remote MCP server is an ``mcp`` bundle whose ``server.yaml`` says
    ``transport: remote``: the server's URL, how it signs in (``oauth``,
    ``key`` or ``none``) and the tools an admin reviewed. It has no image
    and no command. Its MCP server seat runs it as a stdio server whose
    command is the platform's bridge (``python -m motet.core.mcp.remote_bridge``),
    and this module is the one place that turns the one into the other
    (``compile_remote_service``, called from
    ``server_config.normalize_server_config_dict``, which every call,
    listing and lint path goes through).

    The tools the model is offered are the reviewed ones, with the reviewed
    text, never the server's own listing (``tool_review``: the reviewed
    tools a version stores, the schema shape a listing is checked against,
    and the hold every installed server's seat runs under).

Dependencies:
    - motet_sdk.bundle_types: the remote server.yaml shape (``REMOTE_TRANSPORT``, auth kinds, tool states)
    - motet.core.mcp.remote_bridge: the bridge's environment names and the private-address setting
    - motet.core.config: the operator's host lists and the local-only private-address setting

Usage:
    from motet.core.mcp.remote_servers import compile_remote_service, is_remote
    from motet.core.mcp.tool_review import reviewed_tools

    if is_remote(server):
        stdio = compile_remote_service("linear", server)   # transport stdio, the bridge command and env
        tools = reviewed_tools(server)                     # what the version stores and the model reads

Notes:
    - A server with no ``tools`` is a draft, listed for review and never
      published.
    - ``key`` servers read ``mcp_server:<id>:key`` (``key_credential_id``)
      into ``MOTET_REMOTE_MCP_CREDENTIAL`` (``remote_bridge.ENV_CREDENTIAL``);
      the bridge sends it as ``Authorization: Bearer`` or as the raw value
      of ``key_header``.
    - ``oauth`` servers run one instance per user, each with that user's
      sign-in in the same variable. The sign-in is the organization's
      Lockbox definition ``org_<id>`` (``lockbox_services.remote_entry_id``),
      which the compiled server names (``auth: {type: oauth2, entry:
      org_<id>, from: person}``), so each user's token is their entry
      (``oauth:tokens:org_<id>:...``) read through ``Lockbox.use``. The
      sign-in record (``client_credential_id``: the endpoints and the
      client) is read by the API only, which signs in and refreshes.
    - Its instances are released when idle unless its ``server.yaml``
      asks for one per conversation (``lifecycle_duration``).
    - The compiled config carries ``remote_url``, so the server's tool-list
      version names no image on any backend.
    - The bridge runs from its MCP server seat's own root, whose Motet is
      at ``/app``.
    - On Firecracker a remote version has no disk: its MCP server seat is
      started on ``seat_marker(version)`` (``remote:<version>``) where an
      image version names its disk, so the host binds nothing, a new
      version restores the golden rather than a warm snapshot of the old
      one, and the seat runs the bridge from its own root.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from motet_sdk.bundle_types import REMOTE_TRANSPORT

BRIDGE_MODULE = "motet.core.mcp.remote_bridge"
IMAGE_APP_ROOT = "/app"

# What an MCP server seat start names for a remote version, in place of a version disk.
SEAT_MARKER_PREFIX = "remote:"

# server.yaml keys that describe the remote server, not the stdio service its seat runs.
_REMOTE_ONLY_KEYS = ("remote", "tools", "transport")


def is_remote(server: Optional[Dict[str, Any]]) -> bool:
    """Whether a server definition is a remote server (``transport: remote``)."""
    return str((server or {}).get("transport") or "").strip() == REMOTE_TRANSPORT


def seat_marker(bundle_version: str) -> str:
    """What a remote version's MCP server seat start names in place of a disk (``remote:<version>``)."""
    if not bundle_version:
        raise ValueError("a remote server's seat runs a version: none is named")
    return f"{SEAT_MARKER_PREFIX}{bundle_version}"


def is_seat_marker(disk: str) -> bool:
    """Whether a seat start's disk is a remote version's marker rather than a version disk."""
    return str(disk or "").startswith(SEAT_MARKER_PREFIX)


def remote_block(server: Dict[str, Any]) -> Dict[str, Any]:
    found = server.get("remote")
    return dict(found) if isinstance(found, dict) else {}


def remote_auth(server: Dict[str, Any]) -> str:
    """``oauth``, ``key`` or ``none``."""
    return str(remote_block(server).get("auth") or "none")


def key_credential_id(server_id: str) -> str:
    """The vault id an organization's or project's key for its own MCP server (remote or stdio) is stored under."""
    from motet_sdk.vault_ids import mcp_server_key_id

    return mcp_server_key_id(server_id)


def key_auth(server_id: str, env_var: str) -> Dict[str, Any]:
    """The ``auth`` of a tenant's own server that signs in with its key: that key, into ``env_var``."""
    return {"type": "api_key", "env_var": env_var, "credential_keys": [key_credential_id(server_id)]}


def client_credential_id(server_id: str) -> str:
    """The vault id of an organization's sign-in record for an OAuth remote server: its endpoints and client."""
    from motet_sdk.vault_ids import MCP_SERVER_CREDENTIAL_PREFIX

    return f"{MCP_SERVER_CREDENTIAL_PREFIX}{(server_id or '').strip()}:client"


def is_draft(server: Dict[str, Any]) -> bool:
    """A server.yaml with no ``tools`` at all: a remote one so given is listed for review only, never published.

    (An image server's version published for review is ``tenant_server_admin._is_image_draft``.)"""
    return server.get("tools") is None


def _operator_env() -> Dict[str, str]:
    """The operator's settings the bridge reads, passed to it since its process has no other environment."""
    from motet.core.config import get_config

    from motet.core.mcp.remote_bridge import allow_private

    config = get_config()
    env: Dict[str, str] = {}
    if allow_private(config):
        env["MOTET_MCP_REMOTE_ALLOW_PRIVATE"] = "true"
    if config.mcp_remote_allow_domains:
        env["MOTET_MCP_REMOTE_ALLOW_DOMAINS"] = str(config.mcp_remote_allow_domains)
    if config.mcp_remote_deny_domains:
        env["MOTET_MCP_REMOTE_DENY_DOMAINS"] = str(config.mcp_remote_deny_domains)
    return env


def compile_remote_service(service_id: str, server: Dict[str, Any]) -> Dict[str, Any]:
    """A remote server.yaml as the stdio service its seat runs: the bridge, its URL and credential."""
    from motet.core.mcp import remote_bridge as rb

    remote = remote_block(server)
    url = str(remote.get("url") or "").strip()
    env: Dict[str, str] = {rb.ENV_URL: url, rb.ENV_SERVER_ID: service_id, **_operator_env()}
    header = str(remote.get("key_header") or "").strip()
    if header:
        env[rb.ENV_KEY_HEADER] = header
    if server.get("call_timeout_seconds"):
        env[rb.ENV_CALL_TIMEOUT] = str(server["call_timeout_seconds"])
    compiled = {k: v for k, v in server.items() if k not in _REMOTE_ONLY_KEYS}
    compiled.update(transport="stdio", args=["-m", BRIDGE_MODULE], remote_url=url, env=env)
    compiled.setdefault("lifecycle_duration", "idle_timeout")
    # The bridge runs in the server's seat, from the seat's own root, whose Motet is at IMAGE_APP_ROOT.
    compiled["command"] = "python"
    env["PYTHONPATH"] = IMAGE_APP_ROOT
    auth = remote_auth_config(service_id, server)
    if auth is None:
        compiled.pop("auth", None)
    else:
        compiled["auth"] = auth
    return compiled


def remote_auth_config(service_id: str, server: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The ``auth`` a remote server runs with: its key, its users' OAuth tokens, or None for no sign-in."""
    from motet.core.mcp.remote_bridge import ENV_CREDENTIAL

    auth = remote_auth(server)
    if auth == "key":
        return key_auth(service_id, ENV_CREDENTIAL)
    if auth == "oauth":
        # Each user's own sign-in, the organization's definition of the server's sign-in (the instance is per
        # user); the client stays with the API, which signs in and refreshes.
        from motet.core.security.lockbox_services import remote_entry_id
        from motet.core.security.oauth_manager import oauth_tokens_base_key

        entry = remote_entry_id(service_id)
        return {"type": "oauth2", "env_var": ENV_CREDENTIAL, "entry": entry, "from": "person",
                "credential_keys": [oauth_tokens_base_key(entry)]}
    return None


__all__ = [
    "BRIDGE_MODULE",
    "SEAT_MARKER_PREFIX",
    "client_credential_id",
    "compile_remote_service",
    "is_draft",
    "is_remote",
    "is_seat_marker",
    "key_auth",
    "key_credential_id",
    "remote_auth",
    "remote_auth_config",
    "seat_marker",
]
