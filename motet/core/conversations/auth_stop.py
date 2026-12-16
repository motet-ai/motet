"""
Motet - Authorization-Stop Marker

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-14

Description:
    What a turn that stopped for authorization leaves for the next one. A
    tool call that cannot use the caller's lockbox entry ends the turn
    with ``auth_required`` and a card: Connect, Allow or Reconnect. The
    person acts on the card outside the conversation, so the transcript
    holds the refusal and nothing that says it was answered. A model that
    reads it back tends to repeat the refusal without calling the tool.

    The stopped turn therefore stores a marker under
    ``metadata["auth_stop"]`` on its root assistant message. The next turn
    reads it from the conversation's root turn tail, runs the loop even
    for a short reply ("done"), and tells the model in a system message
    to call the tool again: the tool's answer is the only way to know
    whether the person acted.

    Lifecycle is positional: the marker counts while it sits on the newest
    root assistant message, however old that message is. Making a token or
    signing in can take a person longer than any window worth choosing,
    and the note only asks for a new tool call. A turn that completes
    stores no marker, which buries it.

Dependencies:
    - motet.core.conversations.transcript_replay.RootTurnTail: the newest
      root assistant message's metadata, which carries the marker

Usage:
    from motet.core.conversations.auth_stop import (
        auth_stop_transcript_metadata, build_auth_stop_system_message,
        load_auth_stop, stamp_auth_stop,
    )

    # Writer (the turn's auth_required outcome, before history is stored):
    stamp_auth_stop(motet.metadata, card_fields)
    assistant_metadata = auth_stop_transcript_metadata(motet.metadata)

    # Reader (the next turn):
    marker = load_auth_stop(root_turn_tail)
    if marker:
        note = build_auth_stop_system_message(marker)

Notes:
    - The marker holds the service's id and title, the state and the
      entry's kind. It never holds a credential or an account name.
    - ``not_a_person`` leaves no marker: no card can change that answer.
    - The system message asks for a new tool call and states nothing
      about the entry's present state, which this module does not read.
    - A server's title is an organization's own text. It is cut to one
      short line before it is stored and again before it is shown to the
      model, and the message names no tool.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, MutableMapping, Optional

from motet.core.conversations.transcript_replay import RootTurnTail

AUTH_STOP_METADATA_KEY = "auth_stop"

_TITLE_MAX_CHARS = 60

#: What the person does for each state the card can fix. A state missing
#: here (``not_a_person``) leaves no marker.
_ACTIONS: Dict[str, str] = {
    "needs_connection": "connect it",
    "needs_consent": "allow it in this project",
    "needs_reconnect": "reconnect it",
}


def _one_line(value: Any) -> str:
    """A title as one short line: it is an organization's own text and ends up in a system message."""
    return " ".join(str(value or "").split())[:_TITLE_MAX_CHARS]


def build_auth_stop_marker(card: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The marker for a turn that stopped on ``card`` (the card's fields), or None when no card can fix the stop."""
    state = str(card.get("state") or "").strip() or "needs_connection"
    if state not in _ACTIONS:
        return None
    service_id = str(card.get("service_id") or "").strip()
    if not service_id:
        return None
    return {
        "service_id": service_id,
        "display_name": _one_line(card.get("display_name")) or service_id,
        "state": state,
        "kind": str(card.get("kind") or "").strip(),
    }


def stamp_auth_stop(metadata: MutableMapping[str, Any], card: Mapping[str, Any]) -> None:
    """Record on the turn's command ``metadata`` that it stopped on ``card``, for the transcript to store."""
    marker = build_auth_stop_marker(card)
    if marker is None:
        metadata.pop(AUTH_STOP_METADATA_KEY, None)
    else:
        metadata[AUTH_STOP_METADATA_KEY] = marker


def auth_stop_transcript_metadata(metadata: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The turn's marker as the transcript's assistant metadata; empty when the turn did not stop for authorization."""
    marker = (metadata or {}).get(AUTH_STOP_METADATA_KEY)
    return {AUTH_STOP_METADATA_KEY: dict(marker)} if isinstance(marker, dict) and marker else {}


def load_auth_stop(tail: RootTurnTail) -> Optional[Dict[str, Any]]:
    """The marker on the conversation's newest root assistant message, or None.

    There is no time limit: the newest root turn is still the stop the
    person is answering, whether they come back in a minute or a day.
    """
    marker = tail.assistant_metadata.get(AUTH_STOP_METADATA_KEY)
    if not isinstance(marker, dict) or not marker.get("service_id"):
        return None
    return dict(marker)


def build_auth_stop_system_message(marker: Mapping[str, Any]) -> str:
    """The system message that tells the loop to call the tool again after an authorization stop."""
    name = _one_line(marker.get("display_name") or marker.get("service_id")) or "the service"
    action = _ACTIONS.get(str(marker.get("state") or ""), "connect it")
    return (
        f"The previous turn stopped because {name} could not be used until the person chose to {action}. "
        "They do that outside this conversation, so nothing here records whether they have. "
        f"If this request needs {name}, call its tool again now: the tool's answer is the only way to know. "
        f"Do not tell the person that {name} is still waiting unless a tool call in this turn says so."
    )


__all__ = [
    "AUTH_STOP_METADATA_KEY",
    "auth_stop_transcript_metadata",
    "build_auth_stop_marker",
    "build_auth_stop_system_message",
    "load_auth_stop",
    "stamp_auth_stop",
]
