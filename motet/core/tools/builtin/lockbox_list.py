"""
Motet - Lockbox list tool

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    Built-in tool ``core.lockbox_list``: what is in the calling person's
    Lockbox. It lists the entries the person has and the entries the
    organization's installed servers and bundles ask for, each with its
    name, what it takes (a sign-in or a token), its state, the account it
    acts as, what asks for it and, for a token, the last four characters
    stored when it was saved. It reads through ``Lockbox.describe`` and
    never returns a value or anything computed from one.

Dependencies:
    - motet.core.tools.builtin.lockbox_entries: who the call runs as, the entries to list, one entry's row
    - motet.core.security.lockbox.listed: which services a lockbox lists
    - motet.core.security.record_errors: VaultUnavailable (an entry that could not be read)
    - motet.core.tools.registry: registration

Usage:
    User: "What am I connected to?"
    Tool: core.lockbox_list()
    -> {"entries": [{"entry": "github", "name": "GitHub", "takes": "a token", "state": "connected",
                     "kind": "token", "account": "ada-lovelace", "last4": "4f2a", "scope": "organization",
                     "used_by": [{"server": "github", "name": "GitHub", "allowed": True},
                                 {"bundle": "gh-skills", "name": "gh-skills", "allowed": False}]}], ...}

Notes:
    - An entry whose state could not be read (the vault unreachable) is
      listed with ``state: unknown`` and the reason, never as not
      connected, and is counted apart. An entry that is there and does
      not open is listed as ``needs_reconnect`` (``unreadable``): a new
      one replaces it.
    - A service no installed server or bundle asks for and the person has
      no entry for is left out, by the rule the Lockbox API uses
      (``lockbox.listed`` over ``lockbox.entry_askers``).
    - A call that runs as no person (a service principal, a seat, the
      platform) is answered with an error: only a person has a Lockbox.
"""

from typing import Any, Dict, List

import structlog
from pydantic import BaseModel

from ...security.lockbox import listed
from ...security.record_errors import RecordUnreadable, VaultUnavailable
from ..registry import ToolRegistry
from .lockbox_entries import caller, describe, entry_row, held_as, listed_entries, takes, used_by

logger = structlog.get_logger(__name__)

STATE_UNKNOWN = "unknown"


class Params(BaseModel):
    """Schema for the Lockbox list tool: it takes no parameters."""


def run(_params: Dict[str, Any]) -> Dict[str, Any]:
    """List the calling person's Lockbox entries and the entries installed servers and bundles ask for."""
    who, refused = caller()
    if who is None:
        return refused or {"error": "Runtime stack not available"}
    services, asking = listed_entries(who.tenant_id)

    entries: List[Dict[str, Any]] = []
    held: List[str] = []
    for entry, service in sorted(services.items()):
        askers = asking.get(entry) or []
        try:
            described = describe(entry, who)
        except RecordUnreadable as exc:
            # The entry is there and does not open: it is useless, and a new one replaces it.
            logger.error("lockbox_list_entry_unreadable", entry=entry, principal_id=who.principal_id,
                         tenant_id=who.tenant_id, credential_key=getattr(exc, "key", None))
            entries.append({"entry": entry, "name": service["title"], "takes": takes(list(service["kinds"])),
                            "state": "needs_reconnect", "reconnect_reason": "unreadable", "kind": "",
                            "account": "", "scope": "", "used_by": used_by(askers)})
            continue
        except VaultUnavailable as exc:
            # Unknown, not "not connected": the person is not told to connect again over an entry
            # that was only unreachable.
            logger.warning("lockbox_list_entry_unknown", entry=entry, principal_id=who.principal_id,
                           tenant_id=who.tenant_id, error=str(exc), error_type=type(exc).__name__)
            entries.append({"entry": entry, "name": service["title"], "takes": takes(list(service["kinds"])),
                            "state": STATE_UNKNOWN, "state_error": f"{type(exc).__name__}: {exc}", "kind": "",
                            "account": "", "scope": "", "used_by": used_by(askers)})
            continue
        if not listed(described, askers):
            continue  # nothing installed asks for it and the person has none
        row = entry_row(entry, service, described, askers, who.project_id)
        entries.append(row)
        if described.kind:
            held.append(f"{service['title']} ({held_as(described)})")

    order = {"connected": 0, "needs_reconnect": 1, STATE_UNKNOWN: 2, "needs_connection": 3}
    entries.sort(key=lambda row: (order.get(row["state"], 4), row["name"].lower()))
    by_state = {state: [row["name"] for row in entries if row["state"] == state] for state in order}
    waiting = sorted({use["name"] for row in entries if row["state"] == "connected"
                      for use in row["used_by"] if not use["allowed"]})

    if not entries:
        message = ("Your Lockbox is empty, and nothing installed asks for an entry of your own. "
                   "An administrator installs servers and bundles from Manage.")
    else:
        parts = [f"Your Lockbox holds {len(held)} entr{'y' if len(held) == 1 else 'ies'}"
                 + (f": {'; '.join(held)}." if held else ".")]
        if by_state["needs_reconnect"]:
            parts.append(f"Needs reconnect: {', '.join(by_state['needs_reconnect'])}.")
        if by_state["needs_connection"]:
            parts.append(f"Not connected: {', '.join(by_state['needs_connection'])}.")
        if waiting:
            parts.append(f"Connected but not yet allowed in this project for: {', '.join(waiting)}.")
        if by_state[STATE_UNKNOWN]:
            parts.append(f"Could not be checked right now: {', '.join(by_state[STATE_UNKNOWN])}; try again shortly.")
        message = " ".join(parts)

    logger.info("lockbox_listed", total=len(entries), connected=len(by_state["connected"]),
                principal_id=who.principal_id, tenant_id=who.tenant_id, project_id=who.project_id)
    return {
        "entries": entries,
        "total_count": len(entries),
        "connected_count": len(by_state["connected"]),
        "needs_reconnect_count": len(by_state["needs_reconnect"]),
        "not_connected_count": len(by_state["needs_connection"]),
        "unknown_count": len(by_state[STATE_UNKNOWN]),
        "message": message,
    }


def _fmt(res: Dict[str, Any]) -> str:
    """Format result for observation."""
    if "error" in res:
        return f"lockbox_list(error={res['error']})"
    return f"lockbox_list(total={res.get('total_count', 0)}, connected={res.get('connected_count', 0)}) | {res.get('message', '')}"


def register(registry: ToolRegistry) -> None:
    """Register the Lockbox list tool."""
    description = (
        "List what is in the user's Lockbox: the services they have connected and the services this "
        "organization's installed servers and bundles ask them to connect, such as GitHub, Google Workspace, "
        "Slack or Linear. An entry is a sign-in the user made or a token of their own that they saved. Use "
        "when the user asks what they are connected to, which accounts or tokens they have set up, what they "
        "can connect, or why a service asks them to connect. Returns each entry with its name, what it takes "
        "(a sign-in or a token), its state (connected, needs_connection or needs_reconnect), the account it "
        "acts as, the servers and bundles that ask for it and, for a token, its last four characters; never "
        "the token or sign-in itself. Do not use it to connect or remove an entry; call core.lockbox_ask or "
        "core.lockbox_remove for that."
    )

    registry.register(
        name="core.lockbox_list",
        description=description,
        func=run,
        tool_schema=Params,
        triggers=["list:", "show:", "services:", "lockbox_list:", "lockbox:"],
        priority=8,
        observation_formatter=_fmt,
        category="oauth",
        keywords=[
            "lockbox_list", "lockbox", "list", "show", "services", "entries", "token", "tokens", "credential",
            "credentials", "sign-in", "oauth", "integrations", "connections", "status", "connected", "available",
            "accounts", "google", "gmail", "calendar", "drive", "github", "slack", "zoom", "workspace", "check",
            "view", "login", "connect", "sign in",
        ],
        presentation={"activity": "Checking your Lockbox"},
    )


__all__ = ["register"]
