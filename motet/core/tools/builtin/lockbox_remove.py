"""
Motet - Lockbox remove tool

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    Built-in tool ``core.lockbox_remove``: remove a service's entry from the
    calling person's Lockbox ("disconnect GitHub", "log out of Google").
    It removes the entry the person's project uses, as the lockbox removes
    it (``Lockbox.remove_in_use``): the project's own entry when it has
    one, else the person's entry for every project. A token is deleted; a
    sign-in is revoked, at its provider too when it can be. What the entry
    served is asked for again, and the servers that used it stop acting as
    the person.

Dependencies:
    - motet.core.tools.builtin.lockbox_entries: who the call runs as, the known entries, the entry a name means
    - motet.core.security.lockbox: remove_in_use, LockboxError
    - motet.core.utils.async_helpers: Safe async execution in sync tool context

Usage:
    User: "Disconnect my GitHub"
    Tool: core.lockbox_remove(service_id="github")
    -> {"removed": True, "entry": "github", "scope": "organization", "message": "..."}

Notes:
    - On a worker seat the lockbox asks the API to remove the entry under
      the running command's user grant; the seat deletes nothing itself.
    - A call that runs as no person is answered with an error.
    - A vault that cannot be read raises (``VaultUnavailable``). An entry
      that is there and does not open is not removed and the answer says
      so: connecting the service again replaces it.
"""

from typing import Any, Dict

import structlog
from pydantic import BaseModel, Field

from ...security.record_errors import RecordUnreadable
from ..registry import ToolRegistry
from .lockbox_entries import caller, describe, find_entry, held_as, known_entries

logger = structlog.get_logger(__name__)


class Params(BaseModel):
    """Schema for the Lockbox remove tool."""

    service_id: str = Field(
        ...,
        description="The service whose entry to remove: an entry or server id from core.lockbox_list "
                    "(e.g. 'github', 'google_workspace')",
    )


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Remove the entry the calling person's project uses for a service."""
    from motet.core.security.lockbox import SCOPE_PROJECT, LockboxError, get_lockbox

    from ...utils.async_helpers import run_async_safe

    who, refused = caller()
    if who is None:
        return refused or {"error": "Runtime stack not available"}
    service_id = str(params.get("service_id") or "").strip()
    if not service_id:
        return {"error": "service_id is required"}

    services, asking = known_entries(who.tenant_id)
    found = find_entry(service_id, services, asking)
    if found is None:
        return {"removed": False, "error": f"There is no service '{service_id}' in this organization's Lockbox. "
                                           f"Your Lockbox can hold: {sorted(services)}"}
    entry, _server = found
    name = str((services.get(entry) or {}).get("title") or entry)

    try:
        described = describe(entry, who)
    except RecordUnreadable as exc:
        # There and not readable: say so; connecting again replaces it. Key and ids only.
        logger.error("lockbox_remove_entry_unreadable", entry=entry, principal_id=who.principal_id,
                     tenant_id=who.tenant_id, credential_key=getattr(exc, "key", None))
        return {"removed": False, "entry": entry, "display_name": name,
                "error": f"Your {name} entry could not be read, so it was not removed. Connecting {name} "
                         f"again replaces it."}
    if not described.kind:
        return {"removed": False, "entry": entry, "display_name": name,
                "message": f"You have no {name} entry in your Lockbox, so nothing was removed."}
    try:
        scope = run_async_safe(get_lockbox().remove_in_use(entry, who.tenant_id, who.project_id, who.principal_id))
    except LockboxError as exc:
        logger.warning("lockbox_remove_refused", entry=entry, principal_id=who.principal_id,
                       tenant_id=who.tenant_id, error=str(exc))
        return {"removed": False, "entry": entry, "display_name": name, "error": str(exc)}
    if scope is None:
        return {"removed": False, "entry": entry, "display_name": name,
                "message": f"You have no {name} entry in your Lockbox, so nothing was removed."}

    where = "this project's own entry" if scope == SCOPE_PROJECT else "your entry for every project"
    logger.info("lockbox_entry_removed_by_tool", entry=entry, scope=scope, principal_id=who.principal_id,
                tenant_id=who.tenant_id, project_id=who.project_id)
    return {
        "removed": True, "entry": entry, "display_name": name, "kind": described.kind, "scope": scope,
        "message": (f"Removed {name} from your Lockbox ({held_as(described)}; {where}). "
                    f"Tools that used it will ask you to connect it again."),
    }


def _fmt(res: Dict[str, Any]) -> str:
    """Format result for observation."""
    if "error" in res:
        return f"lockbox_remove(error={res['error']})"
    return f"lockbox_remove(removed={bool(res.get('removed'))}, entry={res.get('entry', 'unknown')})"


def register(registry: ToolRegistry) -> None:
    """Register the Lockbox remove tool."""
    description = (
        "Remove a service's entry from the user's Lockbox: the sign-in they made or the token they saved for "
        "GitHub, Google Workspace, Slack, Linear or another service this organization installed. Use when "
        "the user wants to log out, sign out, disconnect, revoke, unlink, or remove a token, credential or "
        "account. It removes the entry this project uses (the project's own, else the one for every "
        "project), and a sign-in is also revoked at its provider. Do not call it unless the user asked to "
        "remove or disconnect: tools that used the entry stop working until they connect again. Returns "
        "removed=true with which entry was removed, or removed=false with a message when there was none."
    )

    registry.register(
        name="core.lockbox_remove",
        description=description,
        func=run,
        tool_schema=Params,
        triggers=["disconnect:", "logout:", "revoke:", "lockbox_remove:", "lockbox:"],
        priority=8,
        observation_formatter=_fmt,
        category="oauth",
        keywords=[
            "lockbox_remove", "lockbox", "logout", "log out", "sign out", "sign-out", "disconnect", "revoke",
            "oauth", "login", "connect", "sign in", "token", "credential", "deauthorize", "unlink", "remove", "access", "disable",
            "integration", "google", "gmail", "calendar", "drive", "github", "slack", "zoom", "workspace",
        ],
        presentation={"activity": "Removing a Lockbox entry"},
    )


__all__ = ["register"]
