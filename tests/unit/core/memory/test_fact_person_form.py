"""
Motet - Facts are written to the person (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    ``as_person_reads`` turns a fact into the second person the person
    reads in their memory and the turn's block says "you" means:

    - third-person forms ("The user lives in Lisbon", "The user's sister");
    - a sentence the person wrote about themselves (starting with I, I'm,
      my, mine or me), first-person words throughout, contractions spelt
      out as extraction writes them;
    - any other sentence unchanged, first-person words in it included
      (a quote, "Call me Sam"), and words that only start with "I" or "my".

Dependencies:
    - motet.core.memory.facts: as_person_reads

Usage:
    pytest tests/unit/core/memory/test_fact_person_form.py -q
"""

from __future__ import annotations

import pytest

from motet.core.memory.facts import as_person_reads


@pytest.mark.parametrize("written,reads", [
    ("The user lives in Lisbon", "You live in Lisbon"),
    ("The user's sister is Maya", "Your sister is Maya"),
    ("I want short answers with bullet points", "You want short answers with bullet points"),
    ("I always prefer a formal tone in emails", "You always prefer a formal tone in emails"),
    ("I'm vegetarian", "You are vegetarian"),
    ("I’m vegetarian", "You are vegetarian"),
    ("i live in Lisbon", "You live in Lisbon"),
    ("I am a nurse", "You are a nurse"),
    ("I was born in Porto and I wasn't happy there", "You were born in Porto and you weren't happy there"),
    ("I was not at the offsite", "You were not at the offsite"),
    ("I've two cats", "You have two cats"),
    ("I'll be in Paris in May", "You will be in Paris in May"),
    ("I'd like measurements in metric", "You'd like measurements in metric"),
    ("My sister lends me her car", "Your sister lends you her car"),
    ("Me and my wife live in Lisbon", "You and your wife live in Lisbon"),
    ("Mine is the blue car", "Yours is the blue car"),
    ("My friend Imogen and I go climbing", "Your friend Imogen and you go climbing"),
])
def test_a_fact_is_turned_to_the_person(written: str, reads: str) -> None:
    assert as_person_reads(written) == reads


@pytest.mark.parametrize("written", [
    "You want no emojis in anything written for you",
    "Call me Sam",
    "Your manager said I should rest",
    "Imagine Dragons is your favourite band",
    "Myriad is the font you use for slides",
])
def test_any_other_sentence_is_unchanged(written: str) -> None:
    assert as_person_reads(written) == written
