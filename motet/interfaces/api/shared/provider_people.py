"""
Motet - What an Identity Provider's People Are Held To

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    A person an organization's identity provider signed in works inside
    what that provider's record names. Which routes they may call is the
    ``limited`` role's permission table; this module holds the rules that
    depend on a request's content:

    - one project, the provider's (another named is 403)
    - a turn on one of the provider's surfaces (another is 403; a request
      that names none gets the provider's first)
    - no ``overrides`` on a turn (400)
    - the agent list shows the agents allowed on those surfaces, by id,
      name and description only, with whether a picker offers each
    - a Lockbox entry is their project's own (``every_project`` is 400)

    Every function takes the principal and does nothing for anyone an
    identity provider did not sign in.

Dependencies:
    - motet.core.security.identity_providers: the provider's record (cached)
    - motet.core.security.provider_principals: which provider vouched for a principal
    - motet.core.commands.public_errors: the refusals' public shape

Usage:
    from motet.interfaces.api.shared.provider_people import provider_surface, refuse_turn_overrides

    surface_id = provider_surface(principal, req.surface_id)
    refuse_turn_overrides(principal, req.overrides)

Notes:
    - A refusal is a ``PublicErrorException``: a status on an HTTP route,
      an ``error`` frame on the chat WebSocket
    - ``provider_of`` reads the record through its per-process cache; a
      provider deleted or disabled since the request authenticated is 403
"""

from __future__ import annotations

from typing import Any, Collection, Dict, List, Optional, TypeVar

import structlog

from motet.core.commands.public_errors import PublicErrorCode, PublicErrorException, public_error
from motet.core.security.provider_principals import principal_provider
from motet.core.security.identity_providers import IdentityProvider, tenant_provider
from motet.core.types import Principal

logger = structlog.get_logger(__name__)

AgentItem = TypeVar("AgentItem")


def _refused(code: PublicErrorCode, message: str) -> PublicErrorException:
    return PublicErrorException(public_error(code, message=message))


def provider_of(principal: Principal) -> Optional[IdentityProvider]:
    """The record of the identity provider that signed ``principal`` in; None for anyone else."""
    provider_id = principal_provider(principal)
    if not provider_id:
        return None
    try:
        provider = tenant_provider(str(principal.tenant_id or ""), provider_id)
    except Exception as exc:
        logger.error("identity_provider_read_failed", tenant_id=principal.tenant_id, provider_id=provider_id,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise PublicErrorException(public_error(PublicErrorCode.UNAVAILABLE)) from exc
    if provider is None or not provider.enabled:
        raise _refused(PublicErrorCode.ACCESS_DENIED, "This sign-in's identity provider is no longer accepted.")
    return provider


def pinned_project(principal: Principal) -> Optional[str]:
    """The one project a provider's person works in (their record's); None for anyone else."""
    return (str(principal.project_id or "") or None) if principal_provider(principal) else None


def provider_surface(principal: Principal, requested: Optional[str]) -> Optional[str]:
    """The surface a turn runs on: ``requested`` for anyone else; for a provider's person one of its surfaces."""
    provider = provider_of(principal)
    if provider is None:
        return requested
    surface = str(requested or "").strip().lower()
    if not surface:
        return provider.surfaces[0]
    if surface not in provider.surfaces:
        logger.info("provider_surface_refused", principal_id=principal.id, tenant_id=principal.tenant_id,
                    provider_id=provider.provider_id, surface_id=surface)
        raise _refused(PublicErrorCode.ACCESS_DENIED, f"This sign-in cannot use the surface {surface!r}.")
    return surface


def refuse_turn_overrides(principal: Principal, overrides: Optional[Any]) -> None:
    """400 when a provider's person sends ``overrides`` with a turn."""
    if overrides and principal_provider(principal):
        raise _refused(PublicErrorCode.INVALID_REQUEST, "This sign-in cannot set overrides on a turn.")


def entry_every_project(principal: Principal, every_project: Optional[bool]) -> Optional[bool]:
    """Whether a Lockbox entry being saved serves every project: the caller's choice (None: the route's
    default) for anyone else; for a provider's person always False, and 400 when they ask for True."""
    if not principal_provider(principal):
        return every_project
    if every_project:
        raise _refused(PublicErrorCode.INVALID_REQUEST,
                       "This sign-in's accounts serve its own project only (every_project must be false).")
    return False


# An agent's fields in a provider's person's list: its ids, its name and description, and ``selectable``
# (false for an agent that only runs inside another's turn, which a picker leaves out but a page still names).
PICKER_FIELDS = ("qualified_id", "agent_id", "display_name", "description", "selectable")


def agents_on_surfaces(agents: List[AgentItem], surfaces: Collection[str]) -> List[AgentItem]:
    """The agents allowed on one of ``surfaces`` (an agent with no allow-list is on every surface)."""
    wanted = set(surfaces)
    return [agent for agent in agents
            if getattr(agent, "allowed_surface_ids", None) is None
            or wanted.intersection(getattr(agent, "allowed_surface_ids") or ())]


def picker_fields(agent: AgentItem) -> Dict[str, Any]:
    """What a provider's person is told of an agent: what a picker shows, and whether it offers the agent."""
    return {name: getattr(agent, name) for name in PICKER_FIELDS}


__all__ = [
    "PICKER_FIELDS", "agents_on_surfaces", "entry_every_project", "picker_fields", "pinned_project", "provider_of",
    "provider_surface", "refuse_turn_overrides",
]
