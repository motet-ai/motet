"""
Motet - What an agent is told about where an app's sign-in reaches

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    A sign-in through an app (GitHub's) reaches only the accounts the app is
    installed on, and only the repositories it was given there. The service
    answers a list or a search without the rest and without saying so, so a
    short answer looks complete. ``reach_note`` is the line that tells the
    agent: where the sign-in reaches, that other repositories are missing
    without an error, and the link where the person installs the app or adds
    repositories.

    ``core.tool_execution`` asks for the note when an agent's own call of an
    MCP tool answered, and puts it on its response under ``REACH_NOTE_KEY``,
    beside the result and never inside it: a workflow step, a bundle or a
    stored copy of the result reads the tool's payload unchanged. The agent
    loop prints it above the observation (``reach_note_of``).

Dependencies:
    - motet.core.security.lockbox: Lockbox.reach (a worker seat asks the API)
    - motet.core.security.vault_mcp_integration: the entry a server acts with
    - motet.core.tools.presentation: the target of a ``core.tool_call`` call

Usage:
    note = reach_note("mcp.github.search_repositories", {}, motet)
    if note:
        response[REACH_NOTE_KEY] = note

Notes:
    - Empty for a server that acts as no person, a token entry, a service
      whose sign-in is no app's, and a reach that is not known. The call's
      answer never fails or changes for it.
    - Every known reach is said, one with all repositories of an account
      included: the person's organization may not have the app.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict

import structlog

from motet.core.tools.presentation import dispatch_target_name

if TYPE_CHECKING:
    from motet.core.commands.context import MotetContext
    from motet.core.security.lockbox import SignInReach

logger = structlog.get_logger(__name__)

#: Key of the note on the tool_execution response, beside ``result``.
REACH_NOTE_KEY = "reach_note"

#: Accounts the note names; the rest are counted.
MAX_NAMED_ACCOUNTS = 10

_SELECTION_WORDS = {"all": "all repositories", "selected": "selected repositories only"}


def reach_note_text(reach: "SignInReach") -> str:
    """The note for one sign-in's reach, in words the agent can pass on."""
    title = reach.title
    if reach.installations:
        named = []
        for item in reach.installations[:MAX_NAMED_ACCOUNTS]:
            words = _SELECTION_WORDS.get(item.repositories)
            named.append(f"{item.account} ({words})" if words else item.account)
        more = len(reach.installations) - len(named)
        where = ", ".join(named) + (f" and {more} more" if more > 0 else "")
        reaches = f"the person's {title} sign-in reaches these accounts, where the app is installed: {where}."
    else:
        reaches = (f"the person's {title} sign-in reaches no private repositories: the app is not installed on any "
                   f"account it can use.")
    link = f" and give them this link to install the app or add repositories: {reach.install_url}" \
        if reach.install_url else f" and that the app is installed, and given repositories, on {title}'s own site"
    return (f"[Note from Motet, not from {title}: {reaches} Private repositories outside that are left out of "
            f"{title}'s answers without an error. If this answer may be missing something the person expects, tell "
            f"them so{link}.]")


def reach_note(tool_name: str, parameters: Any, motet: "MotetContext") -> str:
    """The note for a call of ``tool_name`` that answered, or "" when there is nothing to say.

    ``core.tool_call`` is read as the tool it ran. Whatever stops the reach
    from being learned is logged and gives no note.
    """
    parts = dispatch_target_name(tool_name, parameters).split(".", 2)
    if len(parts) != 3 or parts[0] != "mcp":
        return ""
    service_id = parts[1]
    try:
        from motet.core.security.lockbox import get_lockbox
        from motet.core.security.vault_mcp_integration import get_service_auth_config, person_entry
        from motet.core.utils.async_helpers import run_async_safe

        entry = person_entry(service_id, get_service_auth_config(service_id, motet.tenant_id))
        if not entry:
            return ""
        reach = run_async_safe(get_lockbox().reach(entry, motet.tenant_id, motet.project_id, motet.principal_id))
    except Exception as exc:
        logger.warning("sign_in_reach_unknown", service_id=service_id, tenant_id=motet.tenant_id,
                       error=str(exc)[:200], error_type=type(exc).__name__)
        return ""
    return reach_note_text(reach) if reach is not None else ""


def reach_note_of(response: Any) -> str:
    """The note on a ``core.tool_execution`` response; "" when it carries none."""
    note: Dict[str, Any] = response if isinstance(response, dict) else {}
    text = note.get(REACH_NOTE_KEY)
    return text if isinstance(text, str) else ""


__all__ = ["REACH_NOTE_KEY", "reach_note", "reach_note_of", "reach_note_text"]
