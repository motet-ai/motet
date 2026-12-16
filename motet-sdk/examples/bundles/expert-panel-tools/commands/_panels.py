"""
Motet SDK - Expert Panel Example: Panel Discussion Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Shared ``motet.state`` helpers for the expert panel: the
    record_discussion command writes each finished panel, and the
    recall_discussion tool reads past panels back by topic. Panels live in
    the ``user`` scope (one person in one project), so they survive across
    conversations and stay apart from everyone else's:

    - ``panel:<topic-slug>``: the topic's latest ``MAX_DISCUSSIONS`` panels,
      newest last, each with the optimist's, skeptic's and synthesizer's
      contribution, kept under the 256 KB a state value holds

Dependencies:
    - re / json / datetime: topic slugs, value sizing and timestamps
    - typing only for MotetContext (duck-typed: anything with ``state``)

Usage:
    from ._panels import save_discussion, recall_discussions

    key = save_discussion(motet, topic="remote work", contributions={
        "optimist": "...", "skeptic": "...", "synthesizer": "..."})
    rows, path = recall_discussions(motet, topic="remote work", perspectives=["skeptic"], limit=6)

Notes:
    - Underscore modules are skipped by the command loader but importable via
      ``from ._panels import ...`` (commands) and ``from ..commands._panels``
      (tools).
    - A topic is found by its exact slug first. Failing that, every
      ``panel:`` key is scored by how many of the query's words its slug
      holds, and topics covering at least ``MIN_TOPIC_COVERAGE`` match.
    - Each contribution is cut to ``MAX_CONTRIBUTION_CHARS``; the oldest
      panels are dropped until the value fits.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

SCOPE = "user"
PANEL_PREFIX = "panel:"
PERSPECTIVES = ("optimist", "skeptic", "synthesizer")
MAX_DISCUSSIONS = 3
MAX_CONTRIBUTION_CHARS = 20000
MAX_VALUE_BYTES = 240 * 1024
MAX_SLUG_CHARS = 200
MIN_TOPIC_COVERAGE = 0.8

_WORD = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {"a", "an", "and", "the", "of", "on", "in", "to", "for", "with", "about", "what", "from", "into"}
)


def topic_slug(topic: str) -> str:
    """The topic as a key segment: lowercase words joined by ``-``."""
    slug = "-".join(_WORD.findall(str(topic or "").lower()))[:MAX_SLUG_CHARS].strip("-")
    return slug or "untitled"


def panel_key(topic: str) -> str:
    return f"{PANEL_PREFIX}{topic_slug(topic)}"


def _words(text: str) -> set:
    return {w for w in _WORD.findall(str(text or "").lower()) if w not in _STOPWORDS}


def topic_coverage(query: str, topic: str) -> float:
    """Share of the query's words that the topic holds (0.0 to 1.0)."""
    wanted = _words(query)
    if not wanted:
        return 0.0
    return len(wanted & _words(topic.replace("-", " "))) / len(wanted)


def _fits(value: Any) -> bool:
    return len(json.dumps(value).encode("utf-8")) <= MAX_VALUE_BYTES


def save_discussion(
    motet: Any,
    *,
    topic: str,
    contributions: Dict[str, str],
    conversation_id: Optional[str] = None,
) -> str:
    """Add one finished panel to the topic's record and return its state key."""
    key = panel_key(topic)
    record = motet.state.get(key, scope=SCOPE)
    held = record.get("discussions") if isinstance(record, dict) else None
    discussions = [d for d in held or [] if isinstance(d, dict)]
    discussions.append(
        {
            "held_at": datetime.now(timezone.utc).isoformat(),
            "conversation_id": conversation_id,
            "contributions": {
                name: str(contributions.get(name) or "")[:MAX_CONTRIBUTION_CHARS]
                for name in PERSPECTIVES
                if contributions.get(name)
            },
        }
    )
    value = {"topic": topic, "discussions": discussions[-MAX_DISCUSSIONS:]}
    while len(value["discussions"]) > 1 and not _fits(value):
        value["discussions"] = value["discussions"][1:]
    motet.state.set(key, value, scope=SCOPE)
    return key


def _rows(key: str, record: Any, perspectives: List[str]) -> List[Dict[str, Any]]:
    """One row per contribution, newest panel first, perspectives in panel order."""
    if not isinstance(record, dict):
        return []
    topic = str(record.get("topic") or key[len(PANEL_PREFIX):])
    rows: List[Dict[str, Any]] = []
    for discussion in reversed([d for d in record.get("discussions") or [] if isinstance(d, dict)]):
        contributions = discussion.get("contributions") or {}
        for name in PERSPECTIVES:
            if name in perspectives and contributions.get(name):
                rows.append(
                    {
                        "content": contributions[name],
                        "perspective": name,
                        "topic": topic,
                        "created_at": str(discussion.get("held_at", "")),
                        "conversation_id": discussion.get("conversation_id"),
                        "state_key": key,
                    }
                )
    return rows


def recall_discussions(
    motet: Any, topic: str, perspectives: List[str], limit: int = 6
) -> Tuple[List[Dict[str, Any]], str]:
    """Past contributions on a topic and how they were found.

    The second value is ``"exact"`` (the topic's own key), ``"topic_match"``
    (other topics whose slug covers the query's words) or ``"none"``.
    """
    exact = panel_key(topic)
    rows = _rows(exact, motet.state.get(exact, scope=SCOPE), perspectives)
    if rows:
        return rows[:limit], "exact"
    scored: List[Tuple[float, str]] = []
    for key in motet.state.keys(prefix=PANEL_PREFIX, scope=SCOPE) or []:
        coverage = topic_coverage(topic, key[len(PANEL_PREFIX):])
        if coverage >= MIN_TOPIC_COVERAGE:
            scored.append((coverage, key))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    matched: List[Dict[str, Any]] = []
    for _, key in scored:
        matched.extend(_rows(key, motet.state.get(key, scope=SCOPE), perspectives))
        if len(matched) >= limit:
            break
    if not matched:
        return [], "none"
    return matched[:limit], "topic_match"
