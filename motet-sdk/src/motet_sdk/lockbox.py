"""
Motet SDK - A person's Lockbox entry, as a tools bundle's code uses it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    A person keeps their credentials for outside services in their Lockbox:
    a sign-in to a service, or a token they pasted. A tools bundle's code
    can use one as the person its call runs as, with
    ``motet.lockbox.use("github")``, when all of this holds:

    - the bundle's manifest names the entry exactly under
      ``permissions.entries`` (no globs);
    - its ``config/exec.yaml`` declares the hosts its code reaches
      (``network`` with ``hosts`` or ``none``), which its seat enforces;
    - the person allowed the bundle to use that entry in the project the
      call runs in. The platform asks them the first time.

    ``use`` returns a ``LockboxEntry``: the value (a pasted token, or a
    sign-in's access token, refreshed when due; never a refresh token),
    the account it acts as and when it expires. Read it when you need it
    and do not keep it: nothing is cached between calls, so a person who
    switches the bundle off stops the next read.

    When the entry cannot be used, ``use`` raises
    ``LockboxEntryUnavailable`` with the entry's ``state``:
    ``needs_connection`` (the person has no such entry),
    ``needs_consent`` (they have not allowed this bundle here),
    ``needs_reconnect`` (the service no longer accepts it),
    ``needs_scopes`` (the person's sign-in does not hold a scope the
    manifest names for the entry; ``missing_scopes`` lists them) or
    ``not_a_person`` (the call runs as no person: a ``run_as`` schedule,
    an event handler). Let it propagate in a person's turn: the platform
    answers the turn with the card that lets the person connect, allow or
    reconnect, and the agent calls again.

    A manifest names the scopes a sign-in has to hold with a mapping in
    place of the id::

        permissions:
          entries:
            - github
            - {entry: google_workspace, scopes_needed: ["https://www.googleapis.com/auth/gmail.send"]}

    Until the person's sign-in holds them, ``use`` raises with
    ``needs_scopes`` and the card's Reconnect asks for them, keeping what
    the sign-in already holds.

    ``entries_problems`` is the lint rule for such a bundle, which
    ``motet bundle lint`` and the platform's publish both apply.

Dependencies:
    - dataclasses, typing
    - motet_sdk.bundle_types, motet_sdk.exec_config, motet_sdk.permissions: the lint rule, imported where it runs

Usage:
    from motet_sdk import LockboxEntryUnavailable, motet

    @motet.tool(description="List the caller's repositories.")
    def list_repos() -> dict:
        from motet_sdk import get_motet_context

        github = get_motet_context().lockbox.use("github")   # raises LockboxEntryUnavailable
        response = call_github(token=github.value)             # only to a host config/exec.yaml declares
        return {"account": github.account, "repositories": response}

Notes:
    - Never put ``value`` in a result, an event or a log line. The seat
      replaces an exact copy that slips through; it cannot catch one you
      encode.
    - ``LockboxEntry``'s repr and ``LockboxEntryUnavailable``'s message
      never hold the value.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Mapping, Optional, Sequence, Tuple

STATE_CONNECTED = "connected"
STATE_NEEDS_CONNECTION = "needs_connection"
STATE_NEEDS_CONSENT = "needs_consent"
STATE_NEEDS_RECONNECT = "needs_reconnect"
STATE_NEEDS_SCOPES = "needs_scopes"
STATE_NOT_A_PERSON = "not_a_person"
#: Every state an entry can answer; only ``connected`` carries a value.
ENTRY_STATES: Tuple[str, ...] = (STATE_CONNECTED, STATE_NEEDS_CONNECTION, STATE_NEEDS_CONSENT,
                                 STATE_NEEDS_RECONNECT, STATE_NEEDS_SCOPES, STATE_NOT_A_PERSON)

_WHY = {
    STATE_NEEDS_CONNECTION: "the person has no {entry} entry in their Lockbox",
    STATE_NEEDS_CONSENT: "the person has not allowed this bundle to use their {entry} entry in this project",
    STATE_NEEDS_RECONNECT: "the person's {entry} entry no longer works and needs reconnecting",
    STATE_NEEDS_SCOPES: "the person's {entry} sign-in does not hold every scope this bundle names for it",
    STATE_NOT_A_PERSON: "this call runs as no person, and only a person has Lockbox entries",
}


@dataclass(frozen=True)
class LockboxEntry:
    """A person's Lockbox entry as given to a bundle's code for one use. The value never shows in a repr."""

    entry: str
    value: str = field(repr=False)
    #: ``token`` (a pasted token) or ``sign_in`` (a sign-in's access token).
    kind: str = ""
    #: The account the entry acts as at its service.
    account: str = ""
    #: When the value expires (ISO, UTC), when the service says.
    expires_at: Optional[str] = None
    #: The hosts this bundle's code may reach, as its ``config/exec.yaml`` declares them.
    hosts: Tuple[str, ...] = ()


class LockboxEntryUnavailable(Exception):
    """The entry cannot be used now: ``state`` says why (``needs_connection``, ``needs_consent``,
    ``needs_reconnect``, ``needs_scopes`` or ``not_a_person``). With ``needs_scopes``, ``missing_scopes``
    names the scopes the person's sign-in does not hold."""

    def __init__(self, entry: str, state: str, reason: str = "", missing_scopes: Sequence[str] = ()) -> None:
        self.entry = str(entry or "")
        self.state = str(state or "")
        self.reason = str(reason or "")
        self.missing_scopes: Tuple[str, ...] = tuple(str(s) for s in missing_scopes or ())
        why = _WHY.get(self.state, "its state is {state}").format(entry=self.entry, state=self.state)
        if self.missing_scopes:
            why += f": {', '.join(self.missing_scopes)}"
        super().__init__(f"the Lockbox entry {self.entry!r} cannot be used: {why}"
                         + (f" ({self.reason})" if self.reason else ""))


def entry_from_answer(entry: str, answer: Any) -> LockboxEntry:
    """The ``LockboxEntry`` of a ``lockbox.use`` answer; ``LockboxEntryUnavailable`` for any state but ``connected``."""
    use: Mapping[str, Any] = answer if isinstance(answer, Mapping) else {}
    state = str(use.get("state") or "")
    value = use.get("value")
    if state != STATE_CONNECTED or not isinstance(value, str) or not value:
        missing = use.get("missing_scopes")
        raise LockboxEntryUnavailable(entry, state or STATE_NEEDS_CONNECTION, str(use.get("reason") or ""),
                                      tuple(missing) if isinstance(missing, (list, tuple)) else ())
    hosts = use.get("hosts")
    return LockboxEntry(
        entry=str(entry), value=value, kind=str(use.get("kind") or ""), account=str(use.get("account") or ""),
        expires_at=(str(use["expires_at"]) if use.get("expires_at") else None),
        hosts=tuple(str(h) for h in hosts) if isinstance(hosts, (list, tuple)) else ())


def entries_problems(manifest: Any, files: Mapping[str, Any]) -> List[str]:
    """What keeps a bundle that names a person's Lockbox entry (``permissions.entries``) from being given one.

    It is a ``tools`` bundle (only a bundle's code uses an entry), and its
    ``config/exec.yaml`` declares the hosts that code reaches: ``network``
    with ``hosts`` or ``none``. ``open``, or no declaration, is refused: the
    code could send the value anywhere. Empty for a bundle that names no
    entry.
    """
    from motet_sdk.bundle_types import EXEC_FILES, TYPE_TOOLS, declared_type, parse_yaml
    from motet_sdk.exec_config import NETWORK_OPEN, declared_network
    from motet_sdk.permissions import ENTRIES_AREA, parse_permissions

    entries = parse_permissions(manifest)[0].entries
    if not entries:
        return []
    named = ", ".join(entries)
    if declared_type(manifest) != TYPE_TOOLS:
        return [f"permissions.{ENTRIES_AREA} names {named}, and only a tools bundle's code uses a person's Lockbox "
                "entry: move the code that needs it into a tools bundle"]
    exec_config: Any = None
    for name in EXEC_FILES:
        if name in files:
            exec_config = parse_yaml(files[name])
            break
    try:
        network = declared_network(exec_config) if isinstance(exec_config, Mapping) else None
    except ValueError:
        return []  # the exec file's own lint says what does not read
    if network is None or network.mode == NETWORK_OPEN:
        return [f"permissions.{ENTRIES_AREA} names {named}: a bundle that is given a person's Lockbox entry declares "
                "the hosts its code reaches, so set network in config/exec.yaml to {hosts: [...]} (or none); "
                + ("open is refused for it" if network is not None else "it declares none")]
    return []


__all__ = [
    "ENTRY_STATES", "LockboxEntry", "LockboxEntryUnavailable", "STATE_CONNECTED", "STATE_NEEDS_CONNECTION",
    "STATE_NEEDS_CONSENT", "STATE_NEEDS_RECONNECT", "STATE_NEEDS_SCOPES", "STATE_NOT_A_PERSON", "entries_problems",
    "entry_from_answer",
]
