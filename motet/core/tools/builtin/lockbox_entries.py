"""
Motet - The agent's lockbox tools: what they share

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    The three tools an agent has for a person's Lockbox
    (``core.lockbox_list``, ``core.lockbox_ask``, ``core.lockbox_remove``) read
    it the same way: through ``Lockbox.describe`` and ``Lockbox.state``,
    which answer what the person's own Lockbox view shows and never a
    value. This module is that shared reading: who the call runs as, which
    services the organization's people can have an entry for, which
    installed servers ask for each (what a name the model gave can mean)
    and which installed servers and bundles do (what the list shows), the
    entry a name the model gave means, and the row a tool answers for one
    entry (its name, what it takes, its state, the account it acts as, what
    asks for it and, for a token, the last four stored when it was saved).

Dependencies:
    - motet.core.security.lockbox: describe, state, entry_services, entry_askers, person_refusal
    - motet.core.security.lockbox_uses: the consumers a person allowed, and a skills bundle's level in force
    - motet.core.security.vault_mcp_integration: person_entry_servers (the servers that ask for an entry)
    - motet.core.workers.invoker_context: the identity the running command acts as
    - motet.core.utils.async_helpers: run_async_safe, for the lockbox's coroutines in a sync tool

Usage:
    from motet.core.tools.builtin.lockbox_entries import caller, find_entry, known_entries

    who, refused = caller()
    if refused:
        return refused
    services, asking = known_entries(who.tenant_id)
    found = find_entry("github", services, asking)   # ("github", "github") or None
    services, askers = listed_entries(who.tenant_id)  # the servers and the bundles that ask, for the list

Notes:
    - On a worker seat the lockbox asks the API for a description and a
      state under the running command's user grant; no token reaches the
      seat, and nothing here is computed from one.
    - Only a signed-in person has a Lockbox: a call that runs as a service
      principal, a seat or the platform is answered with an error.
    - A vault that cannot be read raises (``VaultUnavailable``); the list
      tool reports that entry as unknown, never as not connected.
    - A skills bundle counts as allowed only at a level in force: one whose
      installed version declares more than the person answered for is
      waiting for the person again.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import structlog

logger = structlog.get_logger(__name__)

# What a tool row says an entry is made of.
TAKES = {"token": "a token", "sign_in": "a sign-in"}


@dataclass(frozen=True)
class Caller:
    """The person a lockbox tool call runs as."""

    tenant_id: str
    project_id: str
    principal_id: str


def caller() -> Tuple[Optional[Caller], Optional[Dict[str, Any]]]:
    """(the person this call runs as, None), or (None, the error answer) when it runs as no person."""
    from motet.core.security.lockbox import person_refusal
    from motet.core.workers.invoker_context import resolve_current_identity

    from ..registry import get_runtime_stack

    if not get_runtime_stack():
        return None, {"error": "Runtime stack not available"}
    identity = resolve_current_identity()
    refusal = person_refusal(identity.tenant_id, identity.principal_id)
    if refusal:
        logger.info("lockbox_tool_not_a_person", principal_id=identity.principal_id, tenant_id=identity.tenant_id,
                    reason=refusal)
        return None, {"error": "Only a signed-in person has a Lockbox, and this call does not run as one "
                               f"({refusal}). Nothing was read."}
    return Caller(tenant_id=str(identity.tenant_id), project_id=str(identity.project_id or "default"),
                  principal_id=str(identity.principal_id)), None


def known_entries(tenant_id: str) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, str]]]]:
    """(every service a person of the organization can have an entry for, the installed servers that ask for each)."""
    from motet.core.security.lockbox import entry_services
    from motet.core.security.vault_mcp_integration import person_entry_servers

    return entry_services(tenant_id), person_entry_servers(tenant_id)


def listed_entries(tenant_id: str) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    """(every service a person of the organization can have an entry for, the servers and bundles that ask for each)."""
    from motet.core.security.lockbox import entry_askers, entry_services

    return entry_services(tenant_id), entry_askers(tenant_id)


def find_entry(name: str, services: Dict[str, Dict[str, Any]],
               asking: Dict[str, List[Dict[str, str]]]) -> Optional[Tuple[str, Optional[str]]]:
    """(entry, the server that would use it) for a name the model gave, or None when it names nothing here.

    The name is an installed server that asks for an entry, an entry's id,
    or a service's title in any case. The server is the named one, else the
    first installed server that asks for the entry, else None.
    """
    wanted = (name or "").strip()
    if not wanted:
        return None
    for entry, servers in asking.items():
        if any(server["server_id"] == wanted for server in servers):
            return entry, wanted
    named: Optional[str] = wanted if wanted in services else next(
        (known for known, facts in services.items() if str(facts.get("title") or "").lower() == wanted.lower()), None)
    if named is None:
        return None
    asked_by = asking.get(named) or []
    return named, (asked_by[0]["server_id"] if asked_by else None)


def describe(entry: str, who: Caller) -> Any:
    """``Lockbox.describe`` for the caller's project: what their Lockbox view shows, never the value."""
    from motet.core.security.lockbox import get_lockbox
    from motet.core.utils.async_helpers import run_async_safe

    return run_async_safe(get_lockbox().describe(entry, who.tenant_id, who.project_id, who.principal_id))


def takes(kinds: List[str]) -> str:
    """What a service's entry is made of, in words: "a token", "a sign-in" or both."""
    return " or ".join(TAKES[kind] for kind in ("token", "sign_in") if kind in kinds) or "a sign-in"


def held_as(described: Any) -> str:
    """How a held entry reads in a sentence: "token ending 4f2a, as ada-lovelace" or "sign-in, as ada@example.com"."""
    if described.kind == "token":
        words = f"token ending {described.last4}" if described.last4 else "token"
    else:
        words = "sign-in"
    return f"{words}, as {described.account}" if described.account else words


def _in_force(asker: Dict[str, Any], use: Dict[str, Any]) -> bool:
    """Whether a use record lets ``asker`` use the entry now: a skills bundle needs a level in force."""
    from motet.core.security.lockbox_bundles import KIND_SKILLS
    from motet.core.security.lockbox_uses import in_use, level_in_force

    if asker.get("bundle_type") == KIND_SKILLS:
        return level_in_force(use, str(asker.get("access") or "")) is not None
    return in_use(use)


def used_by(askers: List[Dict[str, Any]], uses: Optional[List[Dict[str, Any]]] = None,
            project_id: str = "") -> List[Dict[str, Any]]:
    """What asks for an entry as a tool answers it: each server or bundle, and whether the person allowed it in
    ``project_id``. With no ``uses`` (an entry that could not be read) nothing counts as allowed."""
    held = {use["consumer"]: use for use in uses or [] if use.get("project_id") == project_id}
    return [{("bundle" if asker.get("bundle_id") else "server"): asker.get("bundle_id") or asker["server_id"],
             "name": asker["title"],
             "allowed": asker["consumer"] in held and _in_force(asker, held[asker["consumer"]])}
            for asker in askers]


def entry_row(entry: str, service: Dict[str, Any], described: Any, askers: List[Dict[str, Any]],
              project_id: str) -> Dict[str, Any]:
    """One entry as a tool answers it: what the person's Lockbox view shows. It has no field for the value.

    ``last4`` is there for a token only, and is the four characters the
    lockbox stored when the token was saved. ``used_by`` lists the
    installed servers and bundles that ask for the entry and whether the
    person has allowed each in this project.
    """
    row: Dict[str, Any] = {
        "entry": entry,
        "name": service["title"],
        "takes": takes(list(service.get("kinds") or [])),
        "state": described.state,
        "kind": described.kind,
        "account": described.account,
        "scope": described.scope,
        "used_by": used_by(askers, described.uses, project_id),
    }
    if described.kind == "token" and described.last4:
        row["last4"] = described.last4
    if described.reconnect_reason:
        row["reconnect_reason"] = described.reconnect_reason
    return row


__all__ = ["Caller", "caller", "describe", "entry_row", "find_entry", "held_as", "known_entries", "listed_entries",
           "takes", "used_by"]
