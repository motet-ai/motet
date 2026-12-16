"""
Motet SDK - Background Thinker Example: Insight and Schedule Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
Shared ``motet.state`` helpers for background-thinker commands and tools.
Everything lives in the ``user`` scope (one person in one project), so a
person's insights and schedules survive across conversations and stay
apart from everyone else's:

- ``insights:<topic-slug>``: the topic's reflections, newest last, capped
  at ``MAX_INSIGHTS`` entries and kept under the 256 KB a state value holds
- ``schedule:<topic-slug>``: the schedule start_thinking created for the
  topic, so stop_thinking can find it by topic

``change_schedule`` suspends, resumes or cancels that schedule through
``motet.schedules``, which acts only on the bundle's own schedules.

Dependencies:
- re / json / datetime: topic slugs, value sizing and timestamps
- typing only for MotetContext (duck-typed: anything with ``state`` and
  ``schedules``)

Usage:
  from . import _insights as store
  store.append_insight(motet, topic="quantum computing", content=text, iteration=3)
  rows = store.recall_insights(motet, topic="quantum computing", limit=5)
  store.remember_schedule(motet, topic="quantum computing", schedule_id="sch_1", mode="recurring")
  schedule_id = store.find_schedule_id(motet, topic="quantum computing")
  store.change_schedule(motet, schedule_id, "suspend")  # or "resume" / "cancel"

Notes:
- Underscore modules are skipped by the command loader but importable via
  ``from . import _insights`` (commands) and ``from ..commands._insights``
  (tools).
- A topic is found by its exact slug first. Failing that, every
  ``insights:`` key is scored by how many of the query's words its slug
  holds, and topics covering at least ``MIN_TOPIC_COVERAGE`` match.
- Each reflection is a read-modify-write of one key. Reflections on one
  topic run one schedule tick at a time, so the writes do not race.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

SCOPE = "user"
INSIGHTS_PREFIX = "insights:"
SCHEDULE_PREFIX = "schedule:"
MAX_INSIGHTS = 20
MAX_INSIGHT_CHARS = 8000
MAX_VALUE_BYTES = 240 * 1024
MAX_SLUG_CHARS = 200
MIN_TOPIC_COVERAGE = 0.8

_WORD = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {"a", "an", "and", "the", "of", "on", "in", "to", "for", "with", "about", "what", "from", "into"}
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def topic_slug(topic: str) -> str:
    """The topic as a key segment: lowercase words joined by ``-``."""
    slug = "-".join(_WORD.findall(str(topic or "").lower()))[:MAX_SLUG_CHARS].strip("-")
    return slug or "untitled"


def _words(text: str) -> set:
    return {w for w in _WORD.findall(str(text or "").lower()) if w not in _STOPWORDS}


def topic_coverage(query: str, topic: str) -> float:
    """Share of the query's words that the topic holds (0.0 to 1.0)."""
    wanted = _words(query)
    if not wanted:
        return 0.0
    return len(wanted & _words(topic.replace("-", " "))) / len(wanted)


def insights_key(topic: str) -> str:
    return f"{INSIGHTS_PREFIX}{topic_slug(topic)}"


def schedule_key(topic: str) -> str:
    return f"{SCHEDULE_PREFIX}{topic_slug(topic)}"


def _fits(value: Any) -> bool:
    return len(json.dumps(value).encode("utf-8")) <= MAX_VALUE_BYTES


def load_insights(motet: Any, topic: str) -> List[Dict[str, Any]]:
    """The topic's stored insights, oldest first; empty when there are none."""
    record = motet.state.get(insights_key(topic), scope=SCOPE)
    if not isinstance(record, dict):
        return []
    return [i for i in record.get("insights") or [] if isinstance(i, dict)]


def next_iteration(insights: List[Dict[str, Any]]) -> int:
    """One past the highest iteration stored for the topic."""
    highest = 0
    for item in insights:
        iteration = item.get("iteration")
        if isinstance(iteration, int) and iteration > highest:
            highest = iteration
    return highest + 1


def append_insight(motet: Any, topic: str, content: str, iteration: int) -> str:
    """Add one reflection to the topic's list and return its state key.

    Keeps the newest ``MAX_INSIGHTS`` entries, each cut to
    ``MAX_INSIGHT_CHARS``, and drops the oldest until the value fits.
    """
    key = insights_key(topic)
    insights = load_insights(motet, topic)
    insights.append(
        {"iteration": iteration, "content": str(content or "")[:MAX_INSIGHT_CHARS], "created_at": now_iso()}
    )
    insights = insights[-MAX_INSIGHTS:]
    record = {"topic": topic, "insights": insights, "updated_at": now_iso()}
    while len(record["insights"]) > 1 and not _fits(record):
        record["insights"] = record["insights"][1:]
    motet.state.set(key, record, scope=SCOPE)
    return key


def _rows(key: str, record: Any) -> List[Dict[str, Any]]:
    if not isinstance(record, dict):
        return []
    topic = str(record.get("topic") or key[len(INSIGHTS_PREFIX):])
    return [
        {
            "content": item.get("content", ""),
            "iteration": item.get("iteration", "?"),
            "topic": topic,
            "created_at": str(item.get("created_at", "")),
            "state_key": key,
        }
        for item in record.get("insights") or []
        if isinstance(item, dict)
    ]


def _matching_keys(motet: Any, topic: str) -> List[Tuple[float, str]]:
    exact = insights_key(topic)
    scored: List[Tuple[float, str]] = []
    for key in motet.state.keys(prefix=INSIGHTS_PREFIX, scope=SCOPE) or []:
        if key == exact:
            continue
        coverage = topic_coverage(topic, key[len(INSIGHTS_PREFIX):])
        if coverage >= MIN_TOPIC_COVERAGE:
            scored.append((coverage, key))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return scored


def recall_insights(motet: Any, topic: str, limit: int = 5) -> Tuple[List[Dict[str, Any]], str]:
    """Insights for a topic, newest first, and how they were found.

    The second value is ``"exact"`` (the topic's own key), ``"topic_match"``
    (other topics whose slug covers the query's words) or ``"none"``.
    """
    exact = insights_key(topic)
    rows = _rows(exact, motet.state.get(exact, scope=SCOPE))
    if rows:
        return rows[::-1][:limit], "exact"
    matched: List[Dict[str, Any]] = []
    for _, key in _matching_keys(motet, topic):
        matched.extend(_rows(key, motet.state.get(key, scope=SCOPE))[::-1])
    if not matched:
        return [], "none"
    matched.sort(key=lambda r: r["created_at"], reverse=True)
    return matched[:limit], "topic_match"


def remember_schedule(motet: Any, topic: str, schedule_id: Optional[str], mode: str) -> Optional[str]:
    """Keep the topic's schedule id so stop_thinking can find it; returns the key."""
    if not schedule_id:
        return None
    key = schedule_key(topic)
    motet.state.set(
        key,
        {"topic": topic, "schedule_id": str(schedule_id), "mode": mode, "created_at": now_iso()},
        scope=SCOPE,
    )
    return key


def find_schedule_id(motet: Any, topic: str) -> Optional[str]:
    """The schedule id stored for the topic, or None."""
    record = motet.state.get(schedule_key(topic), scope=SCOPE)
    if isinstance(record, dict) and record.get("schedule_id"):
        return str(record["schedule_id"])
    return None


SCHEDULE_ACTIONS = ("cancel", "suspend", "resume")


def change_schedule(motet: Any, schedule_id: str, action: str) -> Dict[str, Any]:
    """Cancel, suspend or resume the bundle's own schedule; raises when the runtime refuses the change.

    ``cancel`` stops the schedule for good (its record stays, it never fires
    again); ``suspend`` pauses it until ``resume``.
    """
    if action == "cancel":
        return motet.schedules.cancel(schedule_id)
    if action == "suspend":
        return motet.schedules.suspend(schedule_id)
    if action == "resume":
        return motet.schedules.resume(schedule_id)
    raise ValueError(f"Unknown schedule action {action!r}: use one of {', '.join(SCHEDULE_ACTIONS)}")


def forget_schedule(motet: Any, topic: str, schedule_id: str) -> bool:
    """Drop the topic's stored schedule when it is ``schedule_id``; True when dropped."""
    if find_schedule_id(motet, topic) != schedule_id:
        return False
    return bool(motet.state.delete(schedule_key(topic), scope=SCOPE))
