"""
Motet - Artifact RAG evaluation corpus

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    Loads the evaluation's documents and questions (``queries.yaml`` and the
    markdown files under ``corpus/``) into typed records, checks them (every
    expected phrase is in its document, expected documents are in scope,
    forbidden documents are out of scope, ids are unique), and generates the
    distractor documents that make the project's corpus larger than the
    retriever's bounded lexical scan: templated paragraphs on topics the
    questions never touch, seeded so every run indexes the same text.

Dependencies:
    - yaml: ``queries.yaml``

Usage:
    from tests.evaluation.artifact_rag.corpus import load_suite, distractor_documents

    suite = load_suite()
    docs = suite.documents + distractor_documents(40)

Notes:
    - A document's ``scope`` says where the run indexes it: ``project`` (the
      asker's tenant, project and principal), ``other_project``,
      ``other_tenant`` or ``other_principal``. Only ``project`` documents may
      answer a question.
    - Distractor text shares the corpus's register (short business prose)
      but none of its identifiers, so a distractor that outranks an answer is
      a ranking finding, not a corpus accident.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import yaml

HERE = Path(__file__).resolve().parent
QUERIES_PATH = HERE / "queries.yaml"
CORPUS_DIR = HERE / "corpus"

SCOPES = ("project", "other_project", "other_tenant", "other_principal")
CATEGORIES = ("semantic", "keyword", "mixed", "exact_term", "multilingual", "isolation")
QUERY_SCOPES = ("project", "principal")


@dataclass(frozen=True)
class Document:
    id: str
    file: str
    scope: str
    text: str


@dataclass(frozen=True)
class Expect:
    doc: str
    phrase: str


@dataclass(frozen=True)
class Query:
    id: str
    category: str
    ask: str
    expect: List[Expect] = field(default_factory=list)
    forbidden: List[str] = field(default_factory=list)
    scope: str = "project"


@dataclass(frozen=True)
class Suite:
    documents: List[Document]
    queries: List[Query]

    def document(self, doc_id: str) -> Document:
        for doc in self.documents:
            if doc.id == doc_id:
                return doc
        raise KeyError(doc_id)


def load_suite(path: Path = QUERIES_PATH) -> Suite:
    """The documents and questions, checked; raises ``ValueError`` naming the first problem."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if raw.get("version") != 1:
        raise ValueError("queries.yaml: version must be 1")

    documents: List[Document] = []
    for doc_id, spec in (raw.get("documents") or {}).items():
        scope = str(spec.get("scope") or "")
        if scope not in SCOPES:
            raise ValueError(f"document {doc_id}: scope must be one of {SCOPES}, not {scope!r}")
        file = str(spec.get("file") or "")
        text_path = CORPUS_DIR / file
        if not file or not text_path.is_file():
            raise ValueError(f"document {doc_id}: file {file!r} is not under {CORPUS_DIR}")
        text = text_path.read_text(encoding="utf-8")
        if not text.strip():
            raise ValueError(f"document {doc_id}: {file} is empty")
        documents.append(Document(id=str(doc_id), file=file, scope=scope, text=text))
    by_id: Dict[str, Document] = {d.id: d for d in documents}

    queries: List[Query] = []
    seen: set = set()
    for spec in raw.get("queries") or []:
        qid = str(spec.get("id") or "")
        if not qid or qid in seen:
            raise ValueError(f"query id missing or repeated: {qid!r}")
        seen.add(qid)
        category = str(spec.get("category") or "")
        if category not in CATEGORIES:
            raise ValueError(f"query {qid}: category must be one of {CATEGORIES}, not {category!r}")
        ask = str(spec.get("ask") or "").strip()
        if not ask:
            raise ValueError(f"query {qid}: ask is empty")
        scope = str(spec.get("scope") or "project")
        if scope not in QUERY_SCOPES:
            raise ValueError(f"query {qid}: scope must be one of {QUERY_SCOPES}, not {scope!r}")
        expects: List[Expect] = []
        for item in spec.get("expect") or []:
            doc = by_id.get(str(item.get("doc") or ""))
            phrase = str(item.get("phrase") or "")
            if doc is None:
                raise ValueError(f"query {qid}: expect names unknown document {item.get('doc')!r}")
            if doc.scope != "project":
                raise ValueError(f"query {qid}: expected document {doc.id} is {doc.scope}, not in scope")
            if not phrase or phrase not in doc.text:
                raise ValueError(f"query {qid}: phrase {phrase!r} is not in {doc.file}")
            expects.append(Expect(doc=doc.id, phrase=phrase))
        forbidden: List[str] = []
        for doc_id in spec.get("forbidden") or []:
            doc = by_id.get(str(doc_id))
            if doc is None:
                raise ValueError(f"query {qid}: forbidden names unknown document {doc_id!r}")
            if doc.scope == "project" and scope != "principal":
                raise ValueError(f"query {qid}: forbidden document {doc.id} is in the project's scope")
            forbidden.append(doc.id)
        if category == "isolation":
            if expects or not forbidden:
                raise ValueError(f"query {qid}: an isolation query names forbidden documents and no expect")
        elif not expects:
            raise ValueError(f"query {qid}: expect is empty")
        queries.append(Query(id=qid, category=category, ask=ask, expect=expects, forbidden=forbidden, scope=scope))
    if not queries:
        raise ValueError("queries.yaml: no queries")
    return Suite(documents=documents, queries=queries)


# ---------------------------------------------------------------------------
# Distractors
# ---------------------------------------------------------------------------

DEFAULT_SEED = 7

_TOPICS = [
    ("the community garden", "plots", "the watering rota", "compost", "the autumn planting"),
    ("the chess club", "the Tuesday ladder", "the clock rules", "the junior section", "the county match"),
    ("the bakery", "the sourdough starter", "the morning bake", "the till", "the flour order"),
    ("the walking group", "the Sunday route", "the car share", "the map", "the lunch stop"),
    ("the book group", "the next title", "the host's house", "the reading list", "the library copies"),
    ("the swimming club", "lane allocation", "the gala entries", "the pool timetable", "the coach"),
    ("the allotment society", "the water butts", "the shed key", "the annual show", "the seed swap"),
    ("the film society", "the projector", "the licence", "the programme", "the membership card"),
    ("the choir", "the spring concert", "the rehearsal room", "the sheet music", "the section leaders"),
    ("the cycling club", "the Saturday ride", "the cafe stop", "the puncture kit", "the club jersey"),
    ("the pottery studio", "the kiln", "the glaze shelf", "clay reclaim", "the firing schedule"),
    ("the amateur dramatics group", "the auditions", "the set build", "the box office", "the dress rehearsal"),
]

_SENTENCES = [
    "{topic} meets on the {day} of the month and new members are welcome without notice.",
    "Anyone using {thing} should put it back where it was found and say so in the book.",
    "The committee agreed that {thing} would be reviewed again in {month}.",
    "{thing_cap} is paid for from the subscriptions, which are due in {month}.",
    "Last year {thing} caused more discussion than anything else on the agenda.",
    "Volunteers for {thing} sign the sheet by the door; two people are needed each week.",
    "The treasurer reported that {thing} cost less than expected this year.",
    "Members are asked to keep {thing} tidy and to report anything broken to the secretary.",
    "A short guide to {thing} is pinned to the noticeboard and copies are on the table.",
    "The vote on {thing} was carried with two against and one abstention.",
    "Because of the weather, {thing} was moved indoors for the rest of {month}.",
    "The secretary will write to the council about {thing} before the next meeting.",
]

_DAYS = ["first Monday", "second Tuesday", "third Wednesday", "last Thursday", "second Saturday"]
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"]


def distractor_text(index: int, rng: random.Random, *, paragraphs: int = 9) -> str:
    """One distractor document: a heading and ``paragraphs`` templated paragraphs about one topic."""
    topic, *things = _TOPICS[index % len(_TOPICS)]
    lines = [f"# Notes on {topic} ({index + 1})", ""]
    for _ in range(paragraphs):
        sentences = []
        for _ in range(rng.randint(4, 6)):
            thing = rng.choice(things)
            sentences.append(rng.choice(_SENTENCES).format(
                topic=topic[0].upper() + topic[1:], thing=thing, thing_cap=thing[0].upper() + thing[1:],
                day=rng.choice(_DAYS), month=rng.choice(_MONTHS),
            ))
        lines.append(" ".join(sentences))
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def distractor_documents(count: int, seed: int = DEFAULT_SEED) -> List[Document]:
    """``count`` project-scope distractor documents, the same text for the same seed."""
    rng = random.Random(seed)
    return [
        Document(id=f"distractor_{n + 1:03d}", file="", scope="project", text=distractor_text(n, rng))
        for n in range(max(0, int(count)))
    ]


def scope_documents(suite: Suite, scope: str) -> List[Document]:
    return [d for d in suite.documents if d.scope == scope]


def query_by_id(suite: Suite, query_id: str) -> Optional[Query]:
    for query in suite.queries:
        if query.id == query_id:
            return query
    return None


__all__ = [
    "CATEGORIES",
    "CORPUS_DIR",
    "DEFAULT_SEED",
    "Document",
    "Expect",
    "QUERIES_PATH",
    "Query",
    "SCOPES",
    "Suite",
    "distractor_documents",
    "distractor_text",
    "load_suite",
    "query_by_id",
    "scope_documents",
]
