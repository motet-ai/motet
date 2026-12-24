"""
Motet - Provider Prompt Caching Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Shared helpers for Motet's provider prompt-caching policy.
    Adapters use these to:
    - Decide whether ``model_settings.enable_prompt_caching`` should take effect
    for a resolved ``ModelSpec`` (capability-gated; never fails the request).
    - Extract a stable ``prompt_cache_key`` from ``request_context.conversation_id``.
    - Inject that key into OpenAI-compatible request params when appropriate.
    - Move the turn's per-turn system text (``cache_volatile``: memory facts,
      pending-action and hook notes) into the turn's user message
      (``move_turn_notes_into_user_message``), so an adapter that sends
      system text ahead of the messages keeps it out of the cached prefix and
      a cache point in the history stays valid between turns.

Dependencies:
    - motet.core.types.LLMRequest: request settings + request_context
    - motet.core.models.registry.get_model_spec: capability lookup
    - motet.core.models.specs.CAP_PROMPT_CACHING: capability constant

Usage:
    from motet.core.models.adapters.prompt_caching import (
        prompt_caching_enabled,
        conversation_prompt_cache_key,
        apply_prompt_cache_key,
    )

    if prompt_caching_enabled(request, provider="openai"):
        apply_prompt_cache_key(params, request)

Notes:
    - Absence of CAP_PROMPT_CACHING is a no-op (never raises).
    - ``enable_prompt_caching=False`` is not a universal "zero cache hits" switch
      on automatic providers; adapters only skip Motet's optimize-hits wiring.
    - xAI may still set ``prompt_cache_key`` independently (always-on affinity).
    - The Anthropic adapter moves the turn's notes when prompt caching is on.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ...types import LLMRequest, Message, TextPart, is_inbox_message
from ..registry import get_model_spec
from ..specs import CAP_PROMPT_CACHING, ModelSpec
from .base import request_model_name


def prompt_caching_enabled(
    request: LLMRequest,
    *,
    provider: str,
    spec: Optional[ModelSpec] = None,
) -> bool:
    """
    True when the caller opted in and the model advertises CAP_PROMPT_CACHING.

    Missing specs / missing capability → False (policy no-op; never fail).
    """
    settings = request.model_settings or {}
    if not bool(settings.get("enable_prompt_caching", False)):
        return False
    resolved = spec if spec is not None else get_model_spec(provider, request_model_name(request))
    if resolved is None:
        return False
    return CAP_PROMPT_CACHING in (resolved.capabilities or set())


def conversation_prompt_cache_key(request: LLMRequest) -> Optional[str]:
    """Stable cache-routing key from ``request_context.conversation_id``, if present."""
    ctx = request.request_context
    if ctx is None:
        return None
    conversation_id = getattr(ctx, "conversation_id", None)
    if isinstance(conversation_id, str) and conversation_id.strip():
        return conversation_id.strip()
    return None


def apply_prompt_cache_key(
    params: Dict[str, Any],
    request: LLMRequest,
    *,
    provider: str,
    spec: Optional[ModelSpec] = None,
    require_enabled: bool = True,
) -> Dict[str, Any]:
    """
    Set ``prompt_cache_key`` on provider params when a conversation id is available.

    Args:
        params: Mutable provider request params.
        request: Canonical LLM request.
        provider: Provider id for capability lookup.
        spec: Optional pre-resolved ModelSpec.
        require_enabled: When True (default), require enable_prompt_caching + CAP.
            When False, set the key whenever conversation_id is present (xAI-style).
    """
    if require_enabled and not prompt_caching_enabled(request, provider=provider, spec=spec):
        return params
    cache_key = conversation_prompt_cache_key(request)
    if cache_key:
        params["prompt_cache_key"] = cache_key
    return params


def _system_text(message: Message) -> str:
    chunks = [message.content] if message.content and message.content.strip() else []
    for part in getattr(message, "content_parts", None) or []:
        text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
        kind = part.get("type") if isinstance(part, dict) else getattr(part, "type", None)
        if kind == "text" and isinstance(text, str) and text.strip() and text != message.content:
            chunks.append(text)
    return "\n\n".join(chunks)


def turn_message_index(messages: List[Message]) -> Optional[int]:
    """Where the message that started the turn is: the last user message that did not join a running turn.

    What comes before it is the prefix a turn's model calls share, so a message
    that joins the turn later must not move it. None without a user message.
    """
    users = [i for i, m in enumerate(messages) if m.role == "user"]
    return next((i for i in reversed(users) if not is_inbox_message(messages[i])), users[-1] if users else None)


#: Around what the person wrote, once notes sit ahead of it in their message. Without it a model reads
#: the notes and the request as one message: a small one then answers the saved instructions, or asks
#: before doing what was asked. The notes stay unwrapped so that their instructions are still followed.
_USER_OPEN = "<user_message>"
_USER_CLOSE = "</user_message>"


def move_turn_notes_into_user_message(messages: List[Message]) -> List[Message]:
    """``messages`` with each ``cache_volatile`` system message moved into the turn's user message.

    The turn's user message is the one that started it (``turn_message_index``); the notes go
    ahead of its text, in their order, and its own text is then marked ``<user_message>``. Without a
    user message, or without notes, ``messages`` is returned as it is.
    """
    notes = [m for m in messages
             if m.role in ("system", "developer") and (getattr(m, "metadata", None) or {}).get("cache_volatile")]
    turn_index = turn_message_index(messages)
    if not notes or turn_index is None:
        return messages
    text = "\n\n".join(t for t in (_system_text(m) for m in notes) if t)
    turn = messages[turn_index]
    if not text:
        moved = turn
    elif getattr(turn, "content_parts", None):
        parts = [TextPart(text=f"{text}\n\n{_USER_OPEN}"), *(turn.content_parts or []), TextPart(text=_USER_CLOSE)]
        moved = turn.model_copy(update={"content_parts": parts})
    elif turn.content:
        moved = turn.model_copy(update={"content": f"{text}\n\n{_USER_OPEN}\n{turn.content}\n{_USER_CLOSE}"})
    else:
        moved = turn.model_copy(update={"content": text})
    note_ids = {id(m) for m in notes}
    return [moved if i == turn_index else m for i, m in enumerate(messages) if id(m) not in note_ids]


__all__ = [
    "prompt_caching_enabled",
    "conversation_prompt_cache_key",
    "apply_prompt_cache_key",
    "move_turn_notes_into_user_message",
    "turn_message_index",
]
