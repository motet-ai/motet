"""
Motet - Roles defined as a set of permissions

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    The roles whose reach is an allowlist of API routes. A permission is a
    name and the routes it opens (``PERMISSIONS``); a role defined here
    holds a set of permissions (``ROLE_PERMISSIONS``) and may call only
    the routes of those, whatever else the API offers. A route added to
    the API is closed to such a role until it is put in a permission.

    One role is defined this way: ``limited``, held by the people an
    organization's own identity provider signs in
    (``motet.core.security.identity_provider_tokens``). They chat, and
    reach their own conversations, files, accounts, workspaces, memory
    and schedules; they run no tool, command or workflow directly and
    read none of the organization's lists.

    ``route_refusal`` is the check. The API's authentication calls it once
    per request with the matched route, so no route carries a check of its
    own for these roles.

Dependencies:
    - motet.core.security.platform_roles: the role's name

Usage:
    from motet.core.security.role_permissions import route_refusal

    why = route_refusal(principal.roles, "POST", "/api/v1/tools/execute")
    # "The 'limited' role cannot call this route" for a limited person, None for anyone else

Notes:
    - A route is its method and its path template as the router declares
      it (``/api/v1/conversations/{conversation_id}``); a WebSocket
      route's method is ``WS``.
    - A principal with no role defined here is not held to any list: an
      organization's member, its admin and a service account are checked
      by the routes themselves.
    - A permission opens a route, not what the route returns. What a
      route gives the role inside (their own rows only, one project, the
      provider's surfaces) is the route's own rule.
    - ``tests/unit/core/security/test_role_permissions.py`` holds every route in
      the table to the API's router.
"""

from __future__ import annotations

from typing import Dict, FrozenSet, Iterable, Optional, Tuple

from motet.core.security.platform_roles import LIMITED_ROLE

Route = Tuple[str, str]
WEBSOCKET = "WS"


def _routes(prefix: str, *routes: str) -> FrozenSet[Route]:
    """``"GET /{id}"`` entries under ``prefix`` as (method, path) pairs; ``"GET"`` alone is the prefix itself."""
    pairs = []
    for entry in routes:
        method, _, path = entry.partition(" ")
        pairs.append((method, prefix + path))
    return frozenset(pairs)


PERMISSIONS: Dict[str, FrozenSet[Route]] = {
    # A turn, over a response stream or a backend's WebSocket.
    "chat.turn": _routes("/api/v1/chat", "POST", "WS /ws"),
    # Their own turns: reattach after a dropped stream, read the result, stop one.
    "tasks.own": _routes("/api/v1/tasks", "GET /live", "GET /{task_id}", "GET /{task_id}/events",
                         "GET /{task_id}/result", "POST /{task_id}/cancel"),
    "conversations.own": _routes("/api/v1/conversations", "GET", "GET /{conversation_id}",
                                 "PATCH /{conversation_id}", "DELETE /{conversation_id}",
                                 "POST /{conversation_id}/clear"),
    # Their own files, and reading files shared with the project. Not sharing one, and not planning preparation.
    "files.own": _routes(
        "/api/v1/artifacts", "GET", "POST", "DELETE", "GET /files", "DELETE /files", "DELETE /from-chats",
        "GET /indexing-status", "GET /preparation/strategies", "GET /reindex-tasks/{task_id}", "GET /search",
        "DELETE /{artifact_id}", "GET /{artifact_id}/download", "PATCH /{artifact_id}/indexing-policy",
        "GET /{artifact_id}/metadata", "PATCH /{artifact_id}/metadata", "POST /{artifact_id}/open",
        "POST /{artifact_id}/playback-token", "GET /{artifact_id}/preview", "POST /{artifact_id}/reindex",
        "GET /{artifact_id}/stream",
    ),
    # A request their own turn waits on, where the person decides.
    "approvals.own": _routes("/api/v1/approvals", "GET", "GET /{approval_id}", "POST /{approval_id}/approve",
                             "POST /{approval_id}/reject"),
    # Their own connected accounts, what may use them, and the sign-in popup that connects one.
    "accounts.own": (
        _routes("/api/v1/lockbox", "GET /entries", "GET /entries/{entry}", "PUT /entries/{entry}",
                "DELETE /entries/{entry}", "PUT /entries/{entry}/uses/{consumer}",
                "DELETE /entries/{entry}/uses/{consumer}")
        | _routes("/api/v1/oauth", "POST /{provider}/popup-ticket", "POST /{provider}/refresh")
    ),
    # A question an MCP server asked during their own tool call.
    "mcp.asks.own": _routes("/api/v1/mcp", "POST /asks/{ask_id}"),
    # Their chats' workspaces (with keep-awake and previews) and their own workspaces.
    "workspaces.own": (
        _routes("/api/v1/workspaces", "GET /conversations/{conversation_id}",
                "PUT /conversations/{conversation_id}/attachment",
                "DELETE /conversations/{conversation_id}/attachment",
                "GET /conversations/{conversation_id}/keep-awake",
                "POST /conversations/{conversation_id}/keep-awake",
                "DELETE /conversations/{conversation_id}/keep-awake",
                "POST /conversations/{conversation_id}/reset",
                "GET /own", "POST /own", "GET /own/{workspace_id}", "PATCH /own/{workspace_id}",
                "DELETE /own/{workspace_id}", "POST /own/{workspace_id}/reset")
        | _routes("/api/v1/previews", "GET", "POST /{preview_id}/open", "POST /{preview_id}/close",
                  "POST /{preview_id}/wake")
    ),
    # What is remembered about them: read, add, correct, forget, search; and whether a chat is remembered.
    "memory.own": _routes("/api/v1/memories", "GET /facts", "POST /facts", "GET /facts/search",
                          "PATCH /facts/{fact_id}", "DELETE /facts/{fact_id}", "GET /conversations/search",
                          "PUT /conversations/{conversation_id}/extraction"),
    # Schedules an agent made for them: see, pause, resume, remove. Not creating one, which names a command to run.
    "schedules.own": _routes("/api/v1/schedules", "GET", "GET /", "GET /{schedule_id}", "DELETE /{schedule_id}",
                             "DELETE /{schedule_id}/delete", "POST /{schedule_id}/suspend",
                             "POST /{schedule_id}/resume"),
    # What agents did for them and what the checks found.
    "action_record.own": (
        _routes("/api/v1/action-record", "GET /entries", "POST /entries/{entry_id}/open")
        | _routes("/api/v1/checks", "GET /flags")
    ),
    # Sharing turns of their own with the organization's admins.
    "support.own": _routes("/api/v1/support", "GET /preview", "GET /requests", "POST /requests",
                           "POST /requests/{request_id}/withdraw"),
    # The agents they may chat with, by id, name and description.
    "agents.list": _routes("/api/v1/agents", "GET"),
    # What admins can see of them, and who their token is.
    "identity.self": (
        _routes("/api/v1/privacy", "GET /notice") | _routes("/api/v1/identity", "GET /me")
    ),
}

ROLE_PERMISSIONS: Dict[str, FrozenSet[str]] = {
    LIMITED_ROLE: frozenset(PERMISSIONS),
}


def _role_routes(role: str) -> FrozenSet[Route]:
    return frozenset(route for permission in ROLE_PERMISSIONS[role] for route in PERMISSIONS[permission])


_ROUTES_BY_ROLE: Dict[str, FrozenSet[Route]] = {role: _role_routes(role) for role in ROLE_PERMISSIONS}


def permission_roles(roles: Optional[Iterable[str]]) -> Tuple[str, ...]:
    """The roles among ``roles`` whose reach is a permission set."""
    return tuple(role for role in (roles or ()) if role in ROLE_PERMISSIONS)


def is_limited(principal: object) -> bool:
    """True when ``principal`` holds the ``limited`` role."""
    return LIMITED_ROLE in (getattr(principal, "roles", None) or ())


def route_refusal(roles: Optional[Iterable[str]], method: Optional[str], path: str) -> Optional[str]:
    """Why a principal with ``roles`` may not call the route, or None.

    ``path`` is the matched route's template. A principal holding a role
    defined here may call a route only when every such role's permissions
    open it; one holding none is not held to any list.
    """
    route = ((method or WEBSOCKET).upper(), path)
    for role in permission_roles(roles):
        if route not in _ROUTES_BY_ROLE[role]:
            return f"The '{role}' role cannot call this route"
    return None


def role_routes(role: str) -> FrozenSet[Route]:
    """Every route ``role``'s permissions open."""
    return _ROUTES_BY_ROLE[role]


__all__ = [
    "LIMITED_ROLE", "PERMISSIONS", "ROLE_PERMISSIONS", "Route", "WEBSOCKET", "is_limited",
    "permission_roles", "role_routes", "route_refusal",
]
