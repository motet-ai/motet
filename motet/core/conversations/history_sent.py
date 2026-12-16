"""
Motet - Turn History Sent (display record)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    One small record per agent turn that says how much of the conversation
    the model was sent: the history's estimated tokens, the turn's history
    size and the limit that set it, how many earlier turns went in and how
    many of the earliest were left out, and the prompt and cached tokens of
    the turn's model calls. ``agent_turn`` builds it from what
    ``core.prepare_context`` reported (``context_info``) and the turn's
    usage, puts it on the ``end`` / ``agent_turn_complete`` stream frame as
    ``history_sent`` and stores it on the turn's transcript row beside
    ``cost_usd``, so a client shows it live and after a reload. It is
    display metadata: never part of the history a later turn replays.

Dependencies:
    - typing only; the inputs are plain dicts

Usage:
    from motet.core.conversations.history_sent import history_sent_record

    record = history_sent_record(context_info, limited_by="setting", usage=turn_usage)
    # {"tokens": 24100, "size": 80000, "limited_by": "setting", "turns_sent": 12,
    #  "turns_left_out": 0, "prompt_tokens": 51000, "cache_read_tokens": 49980}

Notes:
    - ``tokens`` is the history's estimate (characters / 4; system messages
      count), ``context_info["history_tokens"]``, else ``token_count``.
    - ``turns_sent`` counts earlier turns only (the turn being answered is
      always sent). ``turns_left_out`` is ``context_info["earlier_turns"]``,
      the count the line before the oldest kept turn gives the model (that
      turn's sequence less one), whether the history size cut them or the
      history's start left them out.
    - ``limited_by`` is ``resolve_history_tokens``'s name for the limit:
      ``setting`` (the agent's, else the organization's default, else the
      platform's), ``ceiling`` (the organization's), ``context_window``,
      ``context_window_unknown``, ``price_step``, ``max_prompt_tokens`` or
      ``max_cost_usd``.
    - ``prompt_tokens`` is every model call's whole prompt, cached part
      included; ``cache_read_tokens`` is the part read from the provider's
      cache. Either is left out when no call reported it.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

_COUNT_KEYS = ("tokens", "size", "turns_sent", "turns_left_out", "prompt_tokens", "cache_read_tokens")


def _count(value: Any) -> Optional[int]:
    """A non-negative whole number, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return int(value)


def history_sent_record(
    context_info: Any,
    *,
    limited_by: Optional[str],
    usage: Any,
) -> Optional[Dict[str, Any]]:
    """The turn's history-sent record, or None when ``core.prepare_context`` reported no token count."""
    if not isinstance(context_info, dict):
        return None
    tokens = _count(context_info.get("history_tokens"))
    if tokens is None:
        tokens = _count(context_info.get("token_count"))
    if tokens is None:
        return None
    record: Dict[str, Any] = {"tokens": tokens}
    size = _count(context_info.get("token_budget"))
    if size:
        record["size"] = size
        if limited_by:
            record["limited_by"] = str(limited_by)
    kept = _count(context_info.get("turns_kept"))
    if kept is not None:
        record["turns_sent"] = max(0, kept - 1)
    record["turns_left_out"] = _count(context_info.get("earlier_turns")) or 0
    if isinstance(usage, dict):
        for key in ("prompt_tokens", "cache_read_tokens"):
            number = _count(usage.get(key))
            if number is not None:
                record[key] = number
    return record


def coerce_history_sent(value: Any) -> Optional[Dict[str, Any]]:
    """A stored or framed history-sent record with only its known fields, or None when it has no ``tokens``."""
    if not isinstance(value, dict) or _count(value.get("tokens")) is None:
        return None
    record: Dict[str, Any] = {}
    for key in _COUNT_KEYS:
        number = _count(value.get(key))
        if number is not None:
            record[key] = number
    limited_by = str(value.get("limited_by") or "").strip()
    if limited_by:
        record["limited_by"] = limited_by
    return record


__all__ = ["coerce_history_sent", "history_sent_record"]
