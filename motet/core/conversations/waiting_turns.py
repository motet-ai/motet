"""
Motet - Waiting Turns In A Conversation's History

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Shows the messages of a turn that waits (for an approval, or for a tool its
    client runs) when its conversation is read. Such a turn has stored no
    transcript row yet: what the person sent, what the agent wrote before it
    stopped, and the steps it had taken (model calls and finished tool calls)
    are in the turn's checkpoint. They are rendered from there for the read and
    written nowhere, so the row the finished turn stores is the only copy.

Dependencies:
    - conversations.inbox: which turns of a conversation wait
    - checkpoints: the sealed checkpoint each one continues from
    - transcript_storage: turn_delta, the messages a turn adds to its conversation

Usage:
    page = with_waiting_turns(page, tenant_id=tenant_id, project_id=project_id,
                              principal_id=principal_id, conversation_id=conversation_id)

Notes:
    - Only the newest page of a read carries them (core.conversation_get); the
      model's history (core.prepare_context) does not.
    - A checkpoint that cannot be read is logged and left out: the stored turns
      still read.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, List, Tuple

import structlog

from ..types import Message
from .transcript_replay import TEXT_BEFORE_TOOLS_KEY, text_before_tools_metadata
from .transcript_storage import turn_delta

logger = structlog.get_logger(__name__)

PageEntry = Tuple[Any, Message]


def with_waiting_turns(page: List[PageEntry], *, tenant_id: str, project_id: str, principal_id: str,
                       conversation_id: str) -> List[PageEntry]:
    """``page`` (the newest, in order) with each waiting turn's messages where the turn stopped."""
    out = list(page)
    for stopped_at, messages in _waiting_turns(tenant_id, project_id, principal_id, conversation_id):
        # A turn that ran while this one waited stored its row afterwards, so it reads after it.
        at = next((i for i, (created_at, _) in enumerate(out) if _later(created_at, stopped_at)), len(out))
        out[at:at] = [(stopped_at, message) for message in messages]
    return out


def _later(created_at: Any, than: datetime) -> bool:
    return isinstance(created_at, datetime) and created_at > than


def _waiting_turns(tenant_id: str, project_id: str, principal_id: str,
                   conversation_id: str) -> List[Tuple[datetime, List[Message]]]:
    """``(when it stopped, its messages)`` for each turn that waits, oldest first."""
    from ..checkpoints import load_turn_checkpoint
    from .inbox import ConversationInbox

    turns: List[Tuple[datetime, List[Message]]] = []
    for checkpoint_id in ConversationInbox(tenant_id, conversation_id).suspended():
        try:
            checkpoint = load_turn_checkpoint(tenant_id=tenant_id, project_id=project_id,
                                              checkpoint_id=checkpoint_id)
            if (checkpoint is None or checkpoint.conversation_id != conversation_id
                    or checkpoint.principal_id != principal_id):
                continue
            stopped_at = datetime.fromtimestamp(checkpoint.created_at, tz=timezone.utc)
            turns.append((stopped_at, _messages(checkpoint)))
        except Exception as e:
            logger.warning("waiting_turn_unreadable", conversation_id=conversation_id, checkpoint_id=checkpoint_id,
                           error=str(e), error_type=type(e).__name__, exc_info=True)
    return sorted(turns, key=lambda turn: turn[0])


def _messages(checkpoint: Any) -> List[Message]:
    """What the finished turn will store, up to where it stopped."""
    before, during = turn_delta([Message.model_validate(m) for m in checkpoint.conversation_history or []])
    messages = [*before, *during]
    shown = text_before_tools_metadata({TEXT_BEFORE_TOOLS_KEY: checkpoint.text_before_tools})
    steps = {"model_calls": checkpoint.model_calls, "tool_summaries": checkpoint.tool_summaries}
    shown.update({key: rows for key, rows in steps.items() if rows})
    if shown:  # there is no reply yet: history shows the text above it, and Activity the steps so far
        messages.append(Message(role="assistant", content="", agent_id=checkpoint.agent_id, metadata=shown))
    return messages


__all__ = ["with_waiting_turns"]
