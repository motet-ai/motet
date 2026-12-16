"""
Motet - MCP Server Instance Scope

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Who shares one instance of an MCP server and how long it lives, and the
    floor a package sets on both. A server's ``server.yaml`` declares its
    scope with ``visibility`` (who shares an instance: the ``tenant``, a
    ``project``, or each ``user`` in a project) and ``lifecycle_duration``
    (``permanent``; ``idle_timeout``, released when idle; ``conversation``,
    one per conversation). Instances are keyed by both
    (``protocol.generate_instance_key``).

    What a package declares is its floor: the widest scope it may run with.
    An organization installing another publisher's package may choose a
    narrower scope, never a wider one (Playwright declares one per person
    per conversation, so no organization shares one browser across
    people). The narrower lifetimes an organization chooses between are
    ``idle_timeout`` and ``conversation``; ``permanent`` is the operator's.
    An organization's own server takes any of them (its floor is the
    widest: the whole organization, released when idle).

Dependencies:
    - motet.core.mcp.protocol: the instance spec rules a narrower choice must still meet

Usage:
    from motet.core.mcp.instance_scope import InstanceScope, scope_choices, scope_problem

    floor = InstanceScope.of(package_server)               # what the package declares
    scope_problem(InstanceScope("user", "conversation"), floor)   # "" when allowed
    [s.as_config() for s in scope_choices(floor)]          # what the drawer offers

Notes:
    - A server.yaml that names neither key runs ``project`` / ``permanent``
      (the settings model's defaults); an organization's own servers default to
      ``tenant`` / ``idle_timeout`` when they compile.
    - ``session`` and ``task`` lifetimes are not choices; a package that
      declares one keeps it, and its only choice is narrower sharing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

# Widest first.
SHARES = ("tenant", "project", "user")
LIFETIMES = ("permanent", "idle_timeout", "conversation")
CHOOSABLE_LIFETIMES = ("idle_timeout", "conversation")
DEFAULT_SHARE = "project"
DEFAULT_LIFETIME = "permanent"
# An organization's own server: anything it chooses is no wider than this.
OWN_SERVER_FLOOR_SHARE = "tenant"
OWN_SERVER_LIFETIME = "idle_timeout"
SHARE_WORDS = {"tenant": "the whole organization", "project": "each project", "user": "each person in a project"}
LIFETIME_WORDS = {"permanent": "kept running", "idle_timeout": "released when idle",
                  "conversation": "one per conversation"}


@dataclass(frozen=True)
class InstanceScope:
    """Who shares one instance (``share``, a visibility) and how long it lives (``lifetime``, a lifecycle)."""

    share: str
    lifetime: str

    @classmethod
    def of(cls, server: Optional[Dict[str, Any]], *, share: str = DEFAULT_SHARE,
           lifetime: str = DEFAULT_LIFETIME) -> "InstanceScope":
        """The scope ``server`` declares; ``share`` and ``lifetime`` for what it leaves out."""
        found = server or {}
        return cls(str(found.get("visibility") or share), str(found.get("lifecycle_duration") or lifetime))

    @classmethod
    def own_server_floor(cls) -> "InstanceScope":
        """The widest scope an organization's own server may run with."""
        return cls(OWN_SERVER_FLOOR_SHARE, OWN_SERVER_LIFETIME)

    def as_config(self) -> Dict[str, str]:
        return {"visibility": self.share, "lifecycle_duration": self.lifetime}

    def words(self) -> str:
        """``each person in a project, one per conversation``."""
        return f"{SHARE_WORDS.get(self.share, self.share)}, {LIFETIME_WORDS.get(self.lifetime, self.lifetime)}"


def _rank(values: tuple, value: str) -> int:
    return values.index(value) if value in values else -1


def _spec_problem(server: Dict[str, Any], scope: InstanceScope) -> str:
    """The instance rules for ``server`` run at ``scope`` (a stateful server shared, a person's token)."""
    from motet.core.mcp.protocol import (
        CredentialScope, LifecycleDuration, StateModel, Visibility, validate_instance_spec,
    )

    try:
        validate_instance_spec(
            state_model=StateModel(str(server.get("state_model") or StateModel.STATELESS.value)),
            credential_scope=CredentialScope(str(server.get("credential_scope") or CredentialScope.PROJECT.value)),
            visibility=Visibility(scope.share), lifecycle_duration=LifecycleDuration(scope.lifetime),
            shared_state_allowed=bool(server.get("shared_state_allowed")))
    except ValueError as exc:
        return str(exc)
    return ""


def scope_problem(chosen: InstanceScope, floor: InstanceScope, server: Optional[Dict[str, Any]] = None) -> str:
    """Why ``chosen`` may not run a server whose floor is ``floor`` ("" when it may)."""
    if chosen == floor:
        return _spec_problem(server or {}, chosen)
    if _rank(SHARES, chosen.share) < 0:
        return f"who shares an instance is one of {', '.join(SHARES)}, not {chosen.share!r}"
    if chosen.lifetime != floor.lifetime and chosen.lifetime not in CHOOSABLE_LIFETIMES:
        return f"an instance's lifetime is {' or '.join(CHOOSABLE_LIFETIMES)}, not {chosen.lifetime!r}"
    if _rank(SHARES, chosen.share) < _rank(SHARES, floor.share):
        return (f"one instance for {SHARE_WORDS[chosen.share]} is shared more widely than this server allows "
                f"(one for {SHARE_WORDS.get(floor.share, floor.share)} at most)")
    floor_rank = _rank(LIFETIMES, floor.lifetime)
    if chosen.lifetime != floor.lifetime and (floor_rank < 0 or _rank(LIFETIMES, chosen.lifetime) < floor_rank):
        return (f"an instance {LIFETIME_WORDS[chosen.lifetime]} lives longer than this server allows "
                f"({LIFETIME_WORDS.get(floor.lifetime, floor.lifetime)})")
    return _spec_problem(server or {}, chosen)


def scope_choices(floor: InstanceScope, server: Optional[Dict[str, Any]] = None) -> List[InstanceScope]:
    """Every scope an organization may choose for a server whose floor is ``floor``, widest first."""
    lifetimes = [floor.lifetime] if floor.lifetime not in LIFETIMES else \
        [floor.lifetime] + [lt for lt in CHOOSABLE_LIFETIMES if _rank(LIFETIMES, lt) > _rank(LIFETIMES, floor.lifetime)]
    return [scope for share in SHARES for lifetime in lifetimes
            if not scope_problem(scope := InstanceScope(share, lifetime), floor, server)]


__all__ = [
    "CHOOSABLE_LIFETIMES", "InstanceScope", "LIFETIMES", "LIFETIME_WORDS", "SHARES", "SHARE_WORDS",
    "scope_choices", "scope_problem",
]
