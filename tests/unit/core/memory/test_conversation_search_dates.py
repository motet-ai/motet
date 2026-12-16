"""
Motet - Conversation search: date phrases and scoring helpers (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    ``parse_date_range`` with a fixed "now" (Wednesday 2026-10-14 15:30
    UTC) for every phrase family: today, yesterday, rolling "last / past N
    days|weeks|months" (digits, words, "few", "couple of"), this / last
    week, this / last month, "N days|weeks|months ago", month names after
    "in" / "during" / "back in" or with a year (never an ordinary "may"),
    weekdays, event anchors ("before I moved", "since we got the dog") and
    a question with no date. Then the scoring helpers search fuses:
    keyword coverage (crudely stemmed), names and numbers in the question,
    entity overlap and the best passage of a side.

Dependencies:
    - pytest
    - motet.core.memory.conversation_search: system under test

Usage:
    pytest tests/unit/core/memory/test_conversation_search_dates.py -q

Notes:
    - Windows are compared as ISO strings (UTC); an open side is None.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import pytest

from motet.core.memory.conversation_search import (
    best_passage,
    entity_overlap,
    keyword_coverage,
    parse_date_range,
    query_entities,
)

NOW = datetime(2026, 10, 14, 15, 30, tzinfo=timezone.utc)  # a Wednesday


def _iso(value: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()[:19] if value is not None else None


def _window(question: str) -> Optional[Tuple[Optional[str], Optional[str], str]]:
    found = parse_date_range(question, now=NOW)
    if found is None:
        return None
    assert "anchor" not in found, found
    return _iso(found["start"]), _iso(found["end"]), found["phrase"]


@pytest.mark.parametrize("question, start, end, phrase", [
    # today / yesterday
    ("what did we say earlier today?", "2026-10-14T00:00:00", None, "earlier today"),
    ("this morning you said something about trains", "2026-10-14T00:00:00", None, "this morning"),
    ("what did you tell me yesterday about the boat?", "2026-10-13T00:00:00", "2026-10-14T00:00:00", "yesterday"),
    # rolling windows from now
    ("anything in the last 3 days about visas?", "2026-10-11T15:30:00", None, "last 3 days"),
    ("the past two weeks", "2026-09-30T15:30:00", None, "past two weeks"),
    ("over the last few months", "2026-07-13T15:30:00", None, "last few months"),
    ("in the past couple of weeks", "2026-09-30T15:30:00", None, "past couple of weeks"),
    ("in the past day", "2026-10-13T15:30:00", None, "the past day"),
    ("the past week", "2026-10-07T15:30:00", None, "the past week"),
    # calendar weeks and months
    ("this week", "2026-10-12T00:00:00", None, "this week"),
    ("what did we decide last week?", "2026-10-05T00:00:00", "2026-10-12T00:00:00", "last week"),
    ("this month", "2026-10-01T00:00:00", None, "this month"),
    ("what did I say last month", "2026-09-01T00:00:00", "2026-10-01T00:00:00", "last month"),
    # "ago": a window around the day
    ("three days ago", "2026-10-10T00:00:00", "2026-10-13T00:00:00", "three days ago"),
    ("2 weeks ago", "2026-09-26T15:30:00", "2026-10-04T15:30:00", "2 weeks ago"),
    ("a month ago", "2026-08-29T15:30:00", "2026-09-28T15:30:00", "a month ago"),
    # month names
    ("what did we plan in August?", "2026-08-01T00:00:00", "2026-09-01T00:00:00", "in august"),
    ("during december", "2025-12-01T00:00:00", "2026-01-01T00:00:00", "during december"),  # after now: last year
    ("back in May", "2026-05-01T00:00:00", "2026-06-01T00:00:00", "back in may"),
    ("what did I say in August 2025?", "2025-08-01T00:00:00", "2025-09-01T00:00:00", "in august 2025"),
    ("October 2025", "2025-10-01T00:00:00", "2025-11-01T00:00:00", "october 2025"),
    ("jan 2026", "2026-01-01T00:00:00", "2026-02-01T00:00:00", "jan 2026"),
    ("may I ask what we said in August?", "2026-08-01T00:00:00", "2026-09-01T00:00:00", "in august"),
    # weekdays: the last one before today
    ("on Monday", "2026-10-12T00:00:00", "2026-10-13T00:00:00", "on monday"),
    ("last friday", "2026-10-09T00:00:00", "2026-10-10T00:00:00", "last friday"),
    ("on wednesday", "2026-10-07T00:00:00", "2026-10-08T00:00:00", "on wednesday"),
])
def test_each_date_phrase_family_becomes_a_window(question: str, start: Optional[str], end: Optional[str],
                                                  phrase: str) -> None:
    assert _window(question) == (start, end, phrase)


@pytest.mark.parametrize("question", [
    "what did we decide about the boat?",
    "may I ask what you said about the boat?",
    "I march on regardless",
    "did we decide on the mar station",
    "",
])
def test_a_question_without_a_date_has_no_window(question: str) -> None:
    assert parse_date_range(question, now=NOW) is None


@pytest.mark.parametrize("question, anchor, event", [
    ("what did we talk about before I moved to Lisbon?", "before", "i moved to lisbon"),
    ("anything since we got the dog?", "after", "we got the dog"),
    ("what did I ask after I started the new job.", "after", "i started the new job"),
])
def test_an_event_anchor_is_left_for_the_facts_to_resolve(question: str, anchor: str, event: str) -> None:
    found = parse_date_range(question, now=NOW)
    assert found is not None and (found["anchor"], found["event"]) == (anchor, event)
    assert "start" not in found and found["phrase"].startswith(anchor if anchor != "after" else ("since", "after"))


def test_a_date_phrase_wins_over_an_anchor() -> None:
    assert _window("yesterday, before I left") == ("2026-10-13T00:00:00", "2026-10-14T00:00:00", "yesterday")


def test_now_defaults_to_the_current_time() -> None:
    found: Dict[str, Any] = parse_date_range("today") or {}
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    assert found["start"] == today.timestamp() and found["end"] is None


# --- scoring helpers ---


def test_keyword_coverage_is_the_share_of_question_words_found_stemmed() -> None:
    from motet.core.memory.conversation_search import _terms

    terms = _terms("what did we decide about the boats and the budget?")
    assert terms == {"boat", "budget"}  # stop words gone, plural stemmed
    assert keyword_coverage(terms, "You: Should we buy the blue boat?") == 0.5
    assert keyword_coverage(terms, "The boat fits the budget.") == 1.0
    assert keyword_coverage(set(), "anything") == 0.0
    assert keyword_coverage(_terms("moving"), "We moved last spring") == 1.0  # moving and moved: one stem
    assert keyword_coverage(_terms("studies"), "my study plan") == 1.0


def test_query_entities_are_names_and_numbers_not_the_first_word() -> None:
    assert query_entities("What did Ana say about the 9000 euro budget in Porto?") == {"ana", "9000", "porto"}
    assert query_entities("Lisbon or Porto?") == {"porto"}  # a capital at the start is just the sentence
    assert query_entities("did I say I'm moving?") == set()
    assert query_entities("") == set()


def test_entity_overlap_is_the_share_of_entities_in_the_text() -> None:
    assert entity_overlap({"ana", "porto"}, "Ana booked a flight") == 0.5
    assert entity_overlap(set(), "Ana") == 0.0


def test_best_passage_is_the_matching_sentence_cut_to_length() -> None:
    from motet.core.memory.conversation_search import PASSAGE_CHARS, _terms

    text = "Hello there. The blue boat fits your budget! We can talk about engines later."
    assert best_passage(text, _terms("boat budget"), set()) == "The blue boat fits your budget!"
    assert best_passage(text, _terms("nothing matches"), set()) == "Hello there."  # first sentence on a tie
    assert best_passage("", {"boat"}, set()) == ""
    long = "boat " * 200
    cut = best_passage(long, {"boat"}, set())
    assert len(cut) == PASSAGE_CHARS and cut.endswith("…")
