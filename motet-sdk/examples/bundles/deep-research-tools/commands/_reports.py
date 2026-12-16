"""
Motet SDK - Deep Research Example: Report Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
Shared ``motet.state`` helpers for the deep-research bundle: synthesize
writes a finished report, recall_research reads reports back by topic.
Reports live in the ``user`` scope (one person in one project), so they
survive across conversations and stay apart from everyone else's:

- ``report:<topic-slug>``: the latest report on the topic, with its source
  URLs and counts, kept under the 256 KB a state value holds

Dependencies:
- re / json / datetime: topic slugs, value sizing and timestamps
- typing only for MotetContext (duck-typed: anything with ``state``)

Usage:
  from ._reports import save_report, recall_reports
  key, truncated = save_report(motet, topic="rust async", report=text, source_urls=urls,
                               source_count=3, finding_count=9)
  rows, path = recall_reports(motet, topic="rust async", limit=3)

Notes:
- Underscore modules are skipped by the command loader but importable via
  ``from ._reports import ...`` (commands) and ``from ..commands._reports``
  (tools).
- Running the research again on the same topic replaces the report.
- A topic is found by its exact slug first. Failing that, every
  ``report:`` key is scored by how many of the query's words its slug
  holds, and topics covering at least ``MIN_TOPIC_COVERAGE`` match.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

SCOPE = "user"
REPORT_PREFIX = "report:"
MAX_VALUE_BYTES = 240 * 1024
MAX_SLUG_CHARS = 200
MAX_SOURCE_URLS = 50
MIN_TOPIC_COVERAGE = 0.8

_WORD = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {"a", "an", "and", "the", "of", "on", "in", "to", "for", "with", "about", "what", "from", "into"}
)


def topic_slug(topic: str) -> str:
    """The topic as a key segment: lowercase words joined by ``-``."""
    slug = "-".join(_WORD.findall(str(topic or "").lower()))[:MAX_SLUG_CHARS].strip("-")
    return slug or "untitled"


def report_key(topic: str) -> str:
    return f"{REPORT_PREFIX}{topic_slug(topic)}"


def _words(text: str) -> set:
    return {w for w in _WORD.findall(str(text or "").lower()) if w not in _STOPWORDS}


def topic_coverage(query: str, topic: str) -> float:
    """Share of the query's words that the topic holds (0.0 to 1.0)."""
    wanted = _words(query)
    if not wanted:
        return 0.0
    return len(wanted & _words(topic.replace("-", " "))) / len(wanted)


def _size(value: Any) -> int:
    return len(json.dumps(value).encode("utf-8"))


def save_report(
    motet: Any,
    *,
    topic: str,
    report: str,
    source_urls: List[str],
    source_count: int,
    finding_count: int,
) -> Tuple[str, bool]:
    """Store the topic's report; returns the state key and whether the text was cut to fit."""
    record: Dict[str, Any] = {
        "topic": topic,
        "report": str(report or ""),
        "source_urls": list(source_urls)[:MAX_SOURCE_URLS],
        "source_count": source_count,
        "finding_count": finding_count,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "truncated": False,
    }
    while record["report"] and _size(record) > MAX_VALUE_BYTES:
        text = record["report"]
        record["report"] = text[: int(len(text) * 0.8)]
        record["truncated"] = True
    key = report_key(topic)
    motet.state.set(key, record, scope=SCOPE)
    return key, bool(record["truncated"])


def _row(key: str, record: Any) -> Dict[str, Any]:
    if not isinstance(record, dict):
        return {}
    return {
        "content": record.get("report", ""),
        "topic": record.get("topic") or key[len(REPORT_PREFIX):],
        "source_urls": record.get("source_urls") or [],
        "source_count": record.get("source_count"),
        "finding_count": record.get("finding_count"),
        "created_at": str(record.get("created_at", "")),
        "truncated": bool(record.get("truncated")),
        "state_key": key,
    }


def recall_reports(motet: Any, topic: str, limit: int = 3) -> Tuple[List[Dict[str, Any]], str]:
    """Reports for a topic and how they were found.

    The second value is ``"exact"`` (the topic's own key), ``"topic_match"``
    (the ``limit`` topics whose slug best covers the query's words, best
    first, then newest) or ``"none"``.
    """
    exact = report_key(topic)
    row = _row(exact, motet.state.get(exact, scope=SCOPE))
    if row:
        return [row], "exact"
    scored: List[Tuple[float, str]] = []
    for key in motet.state.keys(prefix=REPORT_PREFIX, scope=SCOPE) or []:
        coverage = topic_coverage(topic, key[len(REPORT_PREFIX):])
        if coverage >= MIN_TOPIC_COVERAGE:
            scored.append((coverage, key))
    # Reports are large, so read only the best-covering ``limit`` topics.
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    rows: List[Tuple[float, Dict[str, Any]]] = []
    for coverage, key in scored[:limit]:
        found = _row(key, motet.state.get(key, scope=SCOPE))
        if found:
            rows.append((coverage, found))
    if not rows:
        return [], "none"
    rows.sort(key=lambda pair: pair[1]["created_at"], reverse=True)
    rows.sort(key=lambda pair: pair[0], reverse=True)
    return [r for _, r in rows[:limit]], "topic_match"
