"""
Motet - Conversation turns test fixture

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Builds a conversation's turns the way
    ``get_conversation_history_from_transcripts`` returns them:
    ``(created_at, Message)`` pairs, oldest first, each user message
    followed by the agent's reply with the same turn time. Summary tests
    hand these to ``motet.core.memory.summaries.run_summary``, which reads
    the turn times to tell what came after a stored summary.

Dependencies:
    - motet.core.types: Message

Usage:
    from tests.fixtures.conversation_turns import chat_turns

    turns = chat_turns("Plan a weekend in Porto", "Book the train too")
    later = chat_turns("And a hotel", start=turns[-1][0], reply="Booked.")

Notes:
    - Turns are a minute apart from ``start`` (default 2026-12-01 12:00 UTC);
      a ``start`` from an earlier call's last turn continues after it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from motet.core.types import Message

DEFAULT_START = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def chat_turns(*user_texts: str, start: Optional[datetime] = None,
               reply: str = "Noted.") -> List[Tuple[datetime, Message]]:
    """One turn per user text, each with ``reply``, a minute apart and after ``start``."""
    first = (start + timedelta(minutes=1)) if start is not None else DEFAULT_START
    out: List[Tuple[datetime, Message]] = []
    for i, text in enumerate(user_texts):
        at = first + timedelta(minutes=i)
        out += [(at, Message(role="user", content=text)), (at, Message(role="assistant", content=reply))]
    return out
