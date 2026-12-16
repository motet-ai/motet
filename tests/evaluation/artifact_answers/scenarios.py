"""
Motet - Artifact answers evaluation scenarios

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    Loads ``scenarios.yaml`` into typed records and checks it against the
    corpus: every attached or library file exists, every ``expect.fact`` is
    planted, and every expected answer term is either in the planted
    sentence or listed as an accepted spelling of it, so a typo in the
    suite fails before a run spends money.

Dependencies:
    - yaml: ``scenarios.yaml``
    - tests.evaluation.artifact_answers.corpus: the files and planted facts

Usage:
    from tests.evaluation.artifact_answers.scenarios import load_suite

    suite = load_suite()
    for scenario in suite.scenarios:
        for turn in scenario.turns:
            print(scenario.id, turn.say, turn.attach)

Notes:
    - ``library`` may name ``distractors``, which stands for every
      distractor document the corpus generates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import yaml

from tests.evaluation.artifact_answers.corpus import MARKDOWN, Corpus, build_corpus

HERE = Path(__file__).resolve().parent
SCENARIOS_PATH = HERE / "scenarios.yaml"


@dataclass(frozen=True)
class Expect:
    """What a turn's reply must say."""

    fact: Optional[str] = None
    any: List[str] = field(default_factory=list)
    all: List[str] = field(default_factory=list)
    none: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class Turn:
    say: str
    attach: List[str] = field(default_factory=list)
    expect: Optional[Expect] = None
    files_needed: bool = True


@dataclass(frozen=True)
class Scenario:
    id: str
    kind: str
    turns: List[Turn]


@dataclass(frozen=True)
class Suite:
    library: List[str]
    scenarios: List[Scenario]
    corpus: Corpus


def _expect(raw: Optional[dict]) -> Optional[Expect]:
    if not raw:
        return None
    return Expect(fact=raw.get("fact"), any=list(raw.get("any") or []), all=list(raw.get("all") or []),
                  none=list(raw.get("none") or []))


def library_files(names: List[str], corpus: Corpus) -> List[str]:
    """``library`` names with ``distractors`` expanded to every distractor document."""
    out: List[str] = []
    for name in names:
        if name == "distractors":
            out += [f.filename for f in corpus.files if f.content_type == MARKDOWN]
        else:
            out.append(name)
    return out


def _normalize(text: str) -> str:
    return " ".join(text.lower().replace("-", " ").split())


def validate(suite: Suite) -> List[str]:
    """Problems with the suite (empty when it is consistent with the corpus)."""
    problems: List[str] = []
    names = {f.filename for f in suite.corpus.files}
    for name in library_files(suite.library, suite.corpus):
        if name not in names:
            problems.append(f"library file {name} is not in the corpus")
    ids = [s.id for s in suite.scenarios]
    if len(ids) != len(set(ids)):
        problems.append("scenario ids are not unique")
    for scenario in suite.scenarios:
        for index, turn in enumerate(scenario.turns):
            where = f"{scenario.id} turn {index}"
            for name in turn.attach:
                if name not in names:
                    problems.append(f"{where}: attached file {name} is not in the corpus")
            expect = turn.expect
            if expect is None:
                continue
            if not (expect.any or expect.all):
                problems.append(f"{where}: expect names no answer terms")
            if not expect.fact:
                continue
            try:
                fact = suite.corpus.fact(expect.fact)
            except KeyError:
                problems.append(f"{where}: fact {expect.fact} is not planted")
                continue
            planted = _normalize(fact.text)
            if expect.any and not any(_normalize(option) in planted for option in expect.any):
                problems.append(f"{where}: no `any` spelling is in the planted sentence of {fact.id}")
    return problems


def load_suite(path: Path = SCENARIOS_PATH, corpus: Optional[Corpus] = None) -> Suite:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    scenarios = [
        Scenario(id=item["id"], kind=item["kind"], turns=[
            Turn(say=t["say"], attach=list(t.get("attach") or []), expect=_expect(t.get("expect")),
                 files_needed=bool(t.get("files_needed", True)))
            for t in item["turns"]
        ])
        for item in raw["scenarios"]
    ]
    return Suite(library=list(raw.get("library") or []), scenarios=scenarios, corpus=corpus or build_corpus())
