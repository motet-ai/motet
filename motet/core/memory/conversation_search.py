"""
Motet - Conversation search: exchange rows and search over a person's own conversations

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    "What did we decide about the boat?" is answered from the person's own
    conversations, on demand. The unit of search is one exchange: a user
    message and the agent's reply to it. After each root turn an exchange
    row is written (``write_exchange``): conversation scope, type
    ``exchange``, the two texts sealed in the row, an embedding of them in
    the tenant's vector index (no text there, like every memory vector
    row) and the turn's time in the row's ``at`` field. Exchange rows are a
    search index of the transcript: long-term recall, the turn's facts
    block and ``core.memory_recall`` never return them, so the agent's
    replies are never claims.

    ``search_conversations`` takes a question and returns passages:

    1. Date phrases in the question ("yesterday", "last week", "in
       August", "three days ago", "before I moved") become a window on the
       exchange's time (``parse_date_range``); an event anchor ("before I
       moved") is resolved from the person's facts (the fact's start).
       The window keeps results to it when the question asks what was
       said then ("what did we decide last week?", ``asks_when_said``);
       otherwise it ranks the window's exchanges first and fills from
       outside it, since a person mentions an event ("what did I buy in
       December?") on another day. A caller's ``since`` / ``until`` is
       always kept to, and the question's date words are then searched as
       words.
    2. A KNN over the person's exchange and summary rows in the project
       gives up to ``SEARCH_CANDIDATES`` rows inside the window, and as
       many again without it when the window only ranks. A summary hit
       brings in its conversation's exchanges (a shelved conversation's
       are in Postgres: the platform scores them against the question and
       returns the best ``SHELVED_EXPANSION``); the person's facts that
       match the question bring in the exchange each was extracted from
       (its evidence turn).
    3. The candidates are decrypted and scored: cosine similarity, keyword
       coverage of the question's words over the exchange's text (crudely
       stemmed), and entity overlap (names and numbers in the question),
       fused into one score that ranks them; a row is kept when its cosine
       clears the text model's search floor (``motet.core.memory.floors``), or the fused score or its keyword
       coverage clears theirs, or, once any row clears, its fused score is
       within ``SEARCH_NEAR_BEST`` of the best (an answer spread over
       several conversations). No plaintext index exists.
    4. The best exchange of each conversation becomes a result: the
       conversation, its title, the date, and the best sentence of what
       the person said and of what the agent said, each labelled with its
       speaker.
    A search limited to one conversation (``search_one_conversation``) ranks
    that conversation's exchanges the same way and returns the best ones with
    the stored text of each side, in the order they were said.

    5. The detailed search (``add_older``) reaches the person's shelved
       conversations: when they have one in the project and the caller
       asks (``include_older``) or nothing else matched, the platform
       scores their newest shelved exchange vectors against the question
       and the best join the scored rows (``via: "older"``) before step 4
       runs again. The result's ``older`` block says whether it was
       available, ran, was refused (too many running) or capped.

Dependencies:
    - motet.core.memory.manager: the store, the vector store, fact recall
    - motet.core.conversations.registry: conversation titles
    - structlog: the search's stats line

Usage:
    from motet.core.memory.conversation_search import parse_date_range, search_conversations, write_exchange

    write_exchange(manager, identity, conversation_id="c1", turn_id="t1",
                   user_text="Should we buy the blue boat?", agent_text="The blue one fits your budget.")
    found = search_conversations(manager, identity, "what did we decide about the boat last week?")
    found["results"][0]["passages"]   # [{"speaker": "you", "text": ...}, {"speaker": "agent", "text": ...}]

    # steps 1-3 and step 4 apart: every scored candidate, then the ones returned
    candidates = score_candidates(manager, identity, "what did I buy in December?")
    best = select_exchanges(candidates.exchanges, strict=candidates.strict)

Notes:
    - Scope is the caller's own conversations in the current project: the
      KNN filters on tenant, principal and project, and every decrypted
      candidate is checked again.
    - A conversation marked "don't remember this chat" is never indexed;
      turning the switch off deletes its exchange rows
      with its summary (``MemoryManager.clear_conversation_search_rows``), and deleting a
      conversation deletes them with its other rows.
    - With vector memory off the search scores the person's newest
      exchanges by keywords only.
    - Dates are UTC.
"""

from __future__ import annotations

import calendar
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

import structlog

from .constants import EXCHANGE_TYPE as _EXCHANGE_TYPE
from .floors import floors
from motet.core.retrieval.term_index import SURFACE_EXCHANGE
from ..types import MemoryItem, MemoryScopeType

logger = structlog.get_logger(__name__)

EXCHANGE_TYPE = _EXCHANGE_TYPE  # the stored type of a transcript record (``motet.core.memory.constants``)
SUMMARY_TYPE = "summary"
#: Each side of an exchange is kept up to this many characters (the turn's
#: transcript keeps the whole text).
EXCHANGE_PART_CHARS = 4000
#: Rows the KNN returns before decrypting and scoring.
SEARCH_CANDIDATES = 50
#: The best summary hits each bring in their conversation's newest rows (exchanges among them).
SUMMARIES_EXPANDED = 3
SUMMARY_EXPANSION = 20
# Exchanges of a shelved conversation (its summary among the best) the platform scores and returns.
SHELVED_EXPANSION = 3
#: Facts whose evidence turn is brought in.
FACT_KEYS = 8
#: Exchanges of one conversation scored when a search is limited to it.
ONE_CONVERSATION_SCAN = 200
#: Results returned by default, and at most.
SEARCH_RESULTS = 5
SEARCH_MAX_RESULTS = 20
#: A result needs cosine similarity of at least the text model's search floor, or a fused score of at least its
#: fused floor (keywords and names helping a weaker match), or keyword coverage of SEARCH_KEYWORD_ALONE. The
#: cosine floors are the model's (``motet.core.memory.floors``: under EmbeddingGemma 2 a question scores 0.68 to
#: 0.80 against the exchange it asks about and up to about 0.77 against unrelated ones, so an identifier said
#: once is the term index's to find). Keyword coverage is model-free.
SEARCH_KEYWORD_ALONE = 0.75
#: Once one record clears a floor, records within this much of the best fused score are kept too: a question
#: whose answer spans conversations ("how many weddings did I go to this year?") finds the ones just under the
#: floor beside the best. Nothing clearing a floor still finds nothing.
SEARCH_NEAR_BEST = 0.05
#: Weights of the fused score.
W_VECTOR, W_KEYWORD, W_ENTITY = 0.55, 0.35, 0.10
#: A passage is the best sentence, cut to this many characters.
PASSAGE_CHARS = 320
#: Without a vector store: the person's newest exchanges scored by keywords.
KEYWORD_ONLY_SCAN = 200

_WORD = re.compile(r"[a-z0-9']+")
_STOP = frozenset(
    "a an and are as at be been but by can could did do does for from had has have how i i'm if in into is it its "
    "me my of on or our so that the their them then there they this to us was we were what when where which who "
    "why will with would you your yours about again any did didn't just tell said say says talk talked discuss "
    "discussed decide decided conversation chat earlier remember ago last week weeks month months year years day "
    "days today yesterday before after since".split()
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


# --- exchange rows ---------------------------------------------------------


def exchange_id(conversation_id: str, turn_id: str) -> str:
    """The exchange row's id: stable per conversation and turn, so a turn indexed twice writes one row."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"motet:exchange:{conversation_id}:{turn_id}"))


def exchange_content(user_text: str, agent_text: str) -> str:
    """The text that is embedded and sealed: who said what."""
    parts = []
    if user_text:
        parts.append(f"You: {user_text}")
    if agent_text:
        parts.append(f"Agent: {agent_text}")
    return "\n".join(parts)


def _clip(text: str, limit: int = EXCHANGE_PART_CHARS) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def write_exchange(manager: Any, identity: Any, *, conversation_id: str, turn_id: str, user_text: str,
                   agent_text: str, at: Optional[float] = None) -> Optional[str]:
    """Store one exchange row (conversation scope, embedding queued); its id, or None when both sides are empty.

    ``identity`` is the person the conversation belongs to, with a
    dispatcher for ``core.memory_vector_index``. Raises on a failed write.
    """
    user, agent = _clip(user_text), _clip(agent_text)
    if not (user or agent):
        return None
    ident = exchange_id(conversation_id, turn_id)
    manager.store_memory(
        content=exchange_content(user, agent), type=EXCHANGE_TYPE, item_id=ident, long_term=True,
        scope=MemoryScopeType.CONVERSATION, motet_context=identity,
        metadata={"conversation_id": conversation_id, "turn_id": turn_id, "at": float(at or time.time()),
                  "exchange": {"user": user, "agent": agent}},
    )
    return ident


def exchange_sides(item: MemoryItem) -> Tuple[str, str]:
    """``(what the person said, what the agent said)`` of an exchange row."""
    sides = (item.metadata or {}).get("exchange") or {}
    return str(sides.get("user") or ""), str(sides.get("agent") or "")


# --- dates -----------------------------------------------------------------

_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTHS.update({name.lower(): i for i, name in enumerate(calendar.month_abbr) if name})
_MONTHS["sept"] = 9
_WEEKDAYS = {name.lower(): i for i, name in enumerate(calendar.day_name)}
_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
            "eight": 8, "nine": 9, "ten": 10, "couple of": 2, "few": 3}
_NUM = r"(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|(?:a )?couple of|(?:a )?few)"
_ANCHOR = re.compile(r"\b(before|after|since)\s+((?:i|we)(?:\s+(?!what\b|which\b|when\b|where\b|who\b|how\b|did\b|do\b|does\b|was\b|were\b)[a-z']+){1,6})")


def _num(raw: str) -> int:
    raw = raw.strip().lower().replace("a couple of", "couple of").replace("a few", "few")
    return int(raw) if raw.isdigit() else _NUMBERS.get(raw, 1)


def _day_start(moment: datetime) -> datetime:
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def _month_bounds(year: int, month: int) -> Tuple[datetime, datetime]:
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=timezone.utc)
    return start, end


def parse_date_range(question: str, *, now: Optional[datetime] = None
                     ) -> Optional[Dict[str, Any]]:
    """The time window a question names, or None.

    Returns ``{"start", "end", "phrase"}`` (epoch seconds, either may be
    None for an open side; ``phrase`` is the words matched) or, for an
    event anchor, ``{"anchor": "before" | "after", "event": "I moved",
    "phrase": ...}`` for the caller to resolve from facts.
    """
    q = " ".join((question or "").lower().split())
    now = now or datetime.now(timezone.utc)
    today = _day_start(now)

    def window(start: Optional[datetime], end: Optional[datetime], phrase: str) -> Dict[str, Any]:
        return {"start": start.timestamp() if start else None, "end": end.timestamp() if end else None,
                "phrase": phrase}

    patterns: List[Tuple[str, Any]] = [
        (r"\b(earlier today|this morning|this afternoon|today)\b", lambda m: window(today, None, m.group(0))),
        (r"\byesterday\b", lambda m: window(today - timedelta(days=1), today, m.group(0))),
        (r"\b(last|past|previous) " + _NUM + r" (days|weeks|months)\b", lambda m: window(
            now - {"days": timedelta(days=1), "weeks": timedelta(weeks=1), "months": timedelta(days=31)}[m.group(3)]
            * _num(m.group(2)), None, m.group(0))),
        (r"\b(the )?(past|last) (day|24 hours)\b", lambda m: window(now - timedelta(days=1), None, m.group(0))),
        (r"\bthis week\b", lambda m: window(today - timedelta(days=today.weekday()), None, m.group(0))),
        (r"\b(last|previous|the other) week\b", lambda m: window(
            today - timedelta(days=today.weekday() + 7), today - timedelta(days=today.weekday()), m.group(0))),
        (r"\b(the )?(past|last) week\b", lambda m: window(now - timedelta(days=7), None, m.group(0))),
        (r"\bthis month\b", lambda m: window(today.replace(day=1), None, m.group(0))),
        (r"\b(last|previous) month\b", lambda m: window(
            *_month_bounds(today.year - (today.month == 1), (today.month - 2) % 12 + 1), m.group(0))),
        (_NUM + r" (day|days) ago\b", lambda m: window(
            today - timedelta(days=_num(m.group(1)) + 1), today - timedelta(days=_num(m.group(1)) - 2), m.group(0))),
        (_NUM + r" (week|weeks) ago\b", lambda m: window(
            now - timedelta(days=7 * _num(m.group(1)) + 4), now - timedelta(days=7 * _num(m.group(1)) - 4),
            m.group(0))),
        (_NUM + r" (month|months) ago\b", lambda m: window(
            now - timedelta(days=31 * _num(m.group(1)) + 15), now - timedelta(days=31 * _num(m.group(1)) - 15),
            m.group(0))),
    ]
    for pattern, build in patterns:
        match = re.search(pattern, q)
        if match:
            return build(match)

    # The first month word that names a month: with a year, or after "in" / "during" ("may I ask" is not May).
    month = next((m for m in re.finditer(r"\b(?:in|during|back in|on)?\s*("
                                         + "|".join(sorted(_MONTHS, key=len, reverse=True))
                                         + r")\b(?:\s+(\d{4}))?", q)
                  if m.group(2) or re.search(r"\b(in|during|back in)\s+" + m.group(1) + r"\b", q)), None)
    if month:
        number = _MONTHS[month.group(1)]
        year = int(month.group(2)) if month.group(2) else (today.year if number <= today.month else today.year - 1)
        start, end = _month_bounds(year, number)
        return window(start, end, month.group(0).strip())

    weekday = re.search(r"\b(?:on |last )(" + "|".join(_WEEKDAYS) + r")\b", q)
    if weekday:
        back = (today.weekday() - _WEEKDAYS[weekday.group(1)]) % 7 or 7
        day = today - timedelta(days=back)
        return window(day, day + timedelta(days=1), weekday.group(0))

    anchor = _ANCHOR.search(q)
    if anchor:
        return {"anchor": anchor.group(1).replace("since", "after"), "event": anchor.group(2).strip(),
                "phrase": anchor.group(0)}
    return None


#: A question about the conversation itself ("what did we decide last week?") dates when it was said; any other
#: date phrase ("what did I buy last Thursday?") may date the event, which the person can mention another day.
_WHEN_SAID = re.compile(
    r"\b(?:we|you)\s+(?:decid|discuss|talk|sa[iy]|agree|chat|mention|t[eo]ll?|recommend|suggest)\w*"
    r"|\bi\s+(?:ask|t[eo]ll?|sa[iy]|mention)\w*\s+you\b|\b(?:conversation|chat)s?\b")


def asks_when_said(question: str) -> bool:
    """Whether the question's date phrase dates the conversation ("what did we decide last week?"), not the event."""
    return bool(_WHEN_SAID.search((question or "").lower()))


def _without_phrase(question: str, phrase: Optional[str]) -> str:
    """The question without its date phrase, for embedding and keyword scoring."""
    if not phrase:
        return question
    cleaned = re.sub(re.escape(phrase), " ", question, flags=re.IGNORECASE)
    cleaned = " ".join(cleaned.split())
    return cleaned or question


def _resolve_anchor(manager: Any, identity: Any, dates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """An event anchor as a window: the start of the best-matching fact (the moment it became true)."""
    event = str(dates.get("event") or "")
    if not event:
        return None
    facts = manager.hybrid_retrieve(event, limit=3, motet_context=identity, current_only=False,
                                    with_project_facts=False)
    best = next((f for f in facts if float((f.metadata or {}).get("search_score") or 0.0) >= floors().anchor_min_similarity
                 or float((f.metadata or {}).get("hybrid_score") or 0.0) >= 0.6), None)
    if best is None or best.fact is None:
        return None
    moment = best.fact.valid_from.timestamp()
    if dates["anchor"] == "before":
        return {"start": None, "end": moment, "phrase": dates["phrase"], "anchor_fact": best.id}
    return {"start": moment, "end": None, "phrase": dates["phrase"], "anchor_fact": best.id}


# --- scoring ---------------------------------------------------------------


def _stem(word: str) -> str:
    for suffix in ("ing", "ied", "ies", "ed", "es", "s"):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            return word[: -len(suffix)] + ("y" if suffix in ("ied", "ies") else "")
    return word


def _terms(text: str) -> Set[str]:
    return {_stem(w) for w in _WORD.findall((text or "").lower()) if len(w) > 1 and w not in _STOP}


def keyword_coverage(query_terms: Set[str], text: str) -> float:
    """Share of the question's content words found in ``text`` (both crudely stemmed)."""
    if not query_terms:
        return 0.0
    return len(query_terms & _terms(text)) / len(query_terms)


def query_entities(question: str) -> Set[str]:
    """Names and numbers in the question (capitalized words not at the sentence start, digits)."""
    from .fusion import question_entities

    return question_entities(question)


def entity_overlap(entities: Set[str], text: str) -> float:
    if not entities:
        return 0.0
    lowered = (text or "").lower()
    return sum(1 for e in entities if e in lowered) / len(entities)


def best_passage(text: str, query_terms: Set[str], entities: Set[str]) -> str:
    """The sentence of ``text`` that best matches the question, cut to ``PASSAGE_CHARS``."""
    sentences = [s.strip() for s in _SENTENCE.split(text or "") if s and s.strip()]
    if not sentences:
        return ""
    scored = sorted(enumerate(sentences), key=lambda pair: (
        keyword_coverage(query_terms, pair[1]) + entity_overlap(entities, pair[1]), -pair[0]), reverse=True)
    best = scored[0][1]
    return best if len(best) <= PASSAGE_CHARS else best[: PASSAGE_CHARS - 1] + "…"


# --- search ----------------------------------------------------------------


def _in_window(at: float, window: Optional[Dict[str, Any]]) -> bool:
    """True when ``at`` is inside the window (no window: always)."""
    if window is None:
        return True
    start, end = window.get("start"), window.get("end")
    return (start is None or at >= start) and (end is None or at < end)


def _row_at(item: MemoryItem) -> float:
    from .valkey_vector_store import row_time

    return row_time(item)


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, tz=timezone.utc).isoformat()


def _epoch(at: Optional[datetime]) -> Optional[float]:
    if at is None:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()


class ScoredExchange(NamedTuple):
    """One candidate exchange as the search scored it."""

    row: MemoryItem
    fused: float
    similarity: float
    keyword: float
    inside: bool  # inside the window (no window: inside)
    clears: bool  # clears a floor on its own


@dataclass
class Candidates:
    """Every exchange and summary a question could return, scored, before any is kept or dropped."""

    window: Optional[Dict[str, Any]]
    strict: bool  # the window keeps results to it; otherwise it ranks them first
    terms: Set[str]
    entities: Set[str]
    exchanges: List[ScoredExchange]
    summary_hits: Dict[str, Tuple[str, float]]  # summary row id: (conversation, similarity)
    summaries: Dict[str, MemoryItem]
    via: Dict[str, Set[str]]
    searched: Dict[str, int]
    text: str = ""  # the question without its date phrase: what the vectors are asked


def score_candidates(manager: Any, identity: Any, question: str, *, since: Optional[datetime] = None,
                     until: Optional[datetime] = None, exclude_conversation: Optional[str] = None,
                     now: Optional[datetime] = None) -> Candidates:
    """The question's window and every candidate exchange the search scores (steps 1 to 3).

    ``search_conversations`` keeps and orders them (``select_exchanges``);
    the LongMemEval evaluation replays other rules on the same list.
    """
    question = (question or "").strip()
    if not question:
        raise ValueError("question must not be empty")
    mem = manager._scoped_kv_store(identity)
    if mem is None:
        raise RuntimeError("Memory store not available for conversation search")
    principal = str(identity.principal_id)

    if since is not None or until is not None:
        start, end = _epoch(since), _epoch(until)
        if start is not None and end is not None and start >= end:
            raise ValueError("since must be before until")
        window: Optional[Dict[str, Any]] = {"start": start, "end": end, "phrase": None}
    else:
        window = parse_date_range(question, now=now)
    if window and window.get("anchor"):
        window = _resolve_anchor(manager, identity, window)
    # since / until, and a question about what was said then, keep to the window; any other date phrase ranks
    # the window's records first and fills from outside it.
    strict = window is not None and (since is not None or until is not None or asks_when_said(question))
    text = _without_phrase(question, window.get("phrase") if window else None)
    terms, entities = _terms(text), query_entities(question)

    sims: Dict[str, float] = {}
    via: Dict[str, Set[str]] = {}

    def offer(memory_id: str, similarity: float, how: str) -> None:
        sims[memory_id] = max(sims.get(memory_id, 0.0), similarity)
        via.setdefault(memory_id, set()).add(how)

    vector = manager._vector_store("conversation_search")
    shelved_rows: Dict[str, MemoryItem] = {}
    summary_hits: Dict[str, Tuple[str, float]] = {}
    knn_hits: Set[str] = set()
    if vector is not None:
        # Inside the window, and, when the window only ranks, outside it too.
        bounds = [(window.get("start"), window.get("end"))] if window else []
        if not strict:
            bounds.append((None, None))
        for at_from, at_to in bounds:
            for hit in vector.query(
                text, top_k=SEARCH_CANDIDATES, tenant_id=identity.tenant_id, principal_id=principal,
                project_id=identity.project_id, memory_types=[EXCHANGE_TYPE, SUMMARY_TYPE],
                at_from=at_from, at_to=at_to,
            ):
                knn_hits.add(hit.id)
                similarity = float((hit.metadata or {}).get("search_score") or 0.0)
                if hit.type == SUMMARY_TYPE and hit.conversation_id:
                    summary_hits[hit.id] = (hit.conversation_id, similarity)
                else:
                    offer(hit.id, similarity, "exchange")
        # The person's facts that answer the question point at the exchange they were learned in.
        for fact in manager.hybrid_retrieve(text, limit=FACT_KEYS, motet_context=identity, current_only=False,
                                            with_project_facts=False):
            evidence = fact.fact.evidence if fact.fact is not None else None
            if evidence and evidence.conversation_id and evidence.turn_id:
                score = float((fact.metadata or {}).get("search_score") or (fact.metadata or {}).get("hybrid_score")
                              or 0.0)
                offer(exchange_id(evidence.conversation_id, evidence.turn_id), score * 0.9, "fact")
        best_summaries = sorted(summary_hits.values(), key=lambda pair: -pair[1])[:SUMMARIES_EXPANDED]
        shelved = set(_shelved(mem, [cid for cid, _similarity in best_summaries]))
        for conversation_id, similarity in best_summaries:
            if conversation_id in shelved:
                continue
            for row in mem.by_conversation(conversation_id, limit=SUMMARY_EXPANSION, types=[EXCHANGE_TYPE]):
                offer(row.id, similarity * 0.8, "summary")
        if shelved:
            # A shelved conversation's exchanges are in Postgres: the platform scores them against the question.
            query_vector = vector.query_vector(text, tenant_id=identity.tenant_id, project_id=identity.project_id)
            for row, cosine in mem.shelved_exchanges(sorted(shelved), query_vector,
                                                     per_conversation=SHELVED_EXPANSION):
                shelved_rows[row.id] = row
                offer(row.id, cosine, "summary")
    else:
        for row in mem.by_principal(principal_id=principal, limit=KEYWORD_ONLY_SCAN, types=[EXCHANGE_TYPE]):
            offer(row.id, 0.0, "recent")
    # The sealed term index: every exchange in the project that shares an informative term with the question,
    # so an identifier or a name said once is a candidate whatever the embedding made of it. Scored below
    # like any candidate (the row's principal, window and keyword coverage decide).
    term_named: Set[str] = set()
    for row_id, _bm25 in mem.term_candidates(text, surface=SURFACE_EXCHANGE, limit=SEARCH_CANDIDATES):
        offer(row_id, 0.0, "term")
        term_named.add(row_id)

    rows = {row.id: row for row in mem.get_many([mid for mid in sims if mid not in shelved_rows])} if sims else {}
    rows.update(shelved_rows)
    stale = [row_id for row_id in term_named if row_id not in rows]
    if stale:
        # Postings of rows that are gone: the index heals as it is used.
        mem.prune_term_postings(stale, surface=SURFACE_EXCHANGE)
    summaries = {row.id: row for row in mem.get_many(list(summary_hits))} if summary_hits else {}
    exchanges: List[ScoredExchange] = []
    for memory_id, similarity in sims.items():
        row = rows.get(memory_id)
        if row is None or row.type != EXCHANGE_TYPE or row.principal_id != principal:
            continue
        if exclude_conversation and row.conversation_id == exclude_conversation:
            continue
        exchanges.append(_scored(row, similarity, terms, entities, window))
    return Candidates(window=window, strict=strict, terms=terms, entities=entities, exchanges=exchanges,
                      summary_hits=summary_hits, summaries=summaries, via=via,
                      searched={"knn_hits": len(knn_hits), "summary_hits": len(summary_hits),
                                "shelved_exchanges": len(shelved_rows),
                                "candidates": len(sims), "decrypted": len(rows) + len(summaries)},
                      text=text)


def _scored(row: MemoryItem, similarity: float, terms: Set[str], entities: Set[str],
            window: Optional[Dict[str, Any]]) -> ScoredExchange:
    """One exchange scored (step 3): cosine, keyword coverage and entity overlap fused, and whether it clears a
    floor on its own."""
    floor = floors()
    keyword = keyword_coverage(terms, row.content)
    fused = W_VECTOR * similarity + W_KEYWORD * keyword + W_ENTITY * entity_overlap(entities, row.content)
    clears = (similarity >= floor.search_min_similarity or fused >= floor.search_min_score
              or keyword >= SEARCH_KEYWORD_ALONE)
    return ScoredExchange(row, fused, similarity, keyword, _in_window(_row_at(row), window), clears)


def add_older(manager: Any, identity: Any, found: Candidates, *,
              exclude_conversation: Optional[str] = None) -> Dict[str, Any]:
    """The detailed search (step 5): every shelved exchange of the person in the project (the newest
    ``OLDER_SCAN_CAP``) compared with the question on the platform; the best ``SEARCH_CANDIDATES`` join
    ``found.exchanges``, scored like the rest. Returns what it did: ``searched``, or ``refused`` with its reason
    when a limit stops it, and the platform's ``scanned``, ``skipped`` and ``capped``."""
    from motet.core.conversations.shelf import OlderSearchRefused

    mem = manager._scoped_kv_store(identity)
    vector = manager._vector_store("conversation_search")
    if mem is None or vector is None or getattr(mem, "older_exchanges", None) is None:
        return {"searched": False, "refused": "unavailable"}
    principal = str(identity.principal_id)
    window = found.window if found.strict else None
    query_vector = vector.query_vector(found.text, tenant_id=identity.tenant_id, project_id=identity.project_id)
    try:
        rows, info = mem.older_exchanges(principal, query_vector, limit=SEARCH_CANDIDATES,
                                         at_from=window.get("start") if window else None,
                                         at_to=window.get("end") if window else None)
    except OlderSearchRefused as refused:
        return {"searched": False, "refused": refused.reason}
    held = {entry.row.id for entry in found.exchanges}
    added = 0
    for row, similarity in rows:
        if row.id in held or row.type != EXCHANGE_TYPE or row.principal_id != principal:
            continue
        if exclude_conversation and row.conversation_id == exclude_conversation:
            continue
        found.exchanges.append(_scored(row, similarity, found.terms, found.entities, found.window))
        found.via.setdefault(row.id, set()).add("older")
        held.add(row.id)
        added += 1
    return {"searched": True, "refused": None, "added": added, **info}


def _shelved(mem: Any, conversation_ids: List[str]) -> List[str]:
    """Which of ``conversation_ids`` are shelved (a store without shelving has none)."""
    find = getattr(mem, "shelved_conversations", None)
    return list(find(conversation_ids)) if find is not None and conversation_ids else []


def select_exchanges(exchanges: List[ScoredExchange], *, strict: bool) -> List[ScoredExchange]:
    """The exchanges the search returns, best first (step 4): kept by a floor or near the best, one per conversation.

    A strict window drops the exchanges outside it; otherwise those inside rank first.
    """
    considered = [entry for entry in exchanges if entry.inside or not strict]
    best = max((entry.fused for entry in considered if entry.clears), default=None)
    kept = [entry for entry in considered
            if entry.clears or (best is not None and entry.fused >= best - SEARCH_NEAR_BEST)]
    kept.sort(key=lambda entry: (entry.inside, entry.fused, _row_at(entry.row)), reverse=True)
    seen: Set[str] = set()
    selected: List[ScoredExchange] = []
    for entry in kept:
        cid = str(entry.row.conversation_id or "")
        if cid not in seen:
            seen.add(cid)
            selected.append(entry)
    return selected


def search_one_conversation(manager: Any, identity: Any, question: str, conversation_id: str, *,
                            limit: int = SEARCH_RESULTS, since: Optional[datetime] = None,
                            until: Optional[datetime] = None) -> Dict[str, Any]:
    """The exchanges of one of the person's conversations that best answer ``question``, each side in full.

    Every exchange is ranked and none is left out by a floor: the caller chose
    the conversation and wants what it holds. The ``limit`` best come in the
    order they were said, with the stored text of each side (up to
    ``EXCHANGE_PART_CHARS``). No results means the conversation has nothing
    stored to search (or nothing between ``since`` and ``until``).
    """
    mem = manager._scoped_kv_store(identity)
    if mem is None:
        raise RuntimeError("Memory store not available for conversation search")
    question = (question or "").strip()
    if not question:
        raise ValueError("question must not be empty")
    principal = str(identity.principal_id)
    limit = max(1, min(int(limit or SEARCH_RESULTS), SEARCH_MAX_RESULTS))
    terms, entities = _terms(question), query_entities(question)
    window = ({"start": _epoch(since), "end": _epoch(until), "phrase": None}
              if since is not None or until is not None else None)
    vector = manager._vector_store("conversation_search")
    rows: Dict[str, MemoryItem] = {}
    sims: Dict[str, float] = {}
    if _shelved(mem, [conversation_id]):
        # Its exchanges are in Postgres: the platform scores them against the question.
        if vector is not None:
            query_vector = vector.query_vector(question, tenant_id=identity.tenant_id, project_id=identity.project_id)
            for row, cosine in mem.shelved_exchanges([conversation_id], query_vector,
                                                     per_conversation=ONE_CONVERSATION_SCAN):
                rows[row.id], sims[row.id] = row, cosine
    else:
        # Read from the conversation itself, so an exchange whose embedding is still queued is found too.
        for row in mem.by_conversation(conversation_id, limit=ONE_CONVERSATION_SCAN, types=[EXCHANGE_TYPE]):
            rows[row.id] = row
        if vector is not None:
            for hit in vector.query(question, top_k=SEARCH_CANDIDATES, tenant_id=identity.tenant_id,
                                    principal_id=principal, project_id=identity.project_id,
                                    conversation_id=conversation_id, memory_types=[EXCHANGE_TYPE]):
                sims[hit.id] = float((hit.metadata or {}).get("search_score") or 0.0)
    held = [_scored(row, sims.get(row.id, 0.0), terms, entities, window) for row in rows.values()
            if row.type == EXCHANGE_TYPE and row.principal_id == principal]
    held = [entry for entry in held if entry.inside]
    best = sorted(held, key=lambda entry: (entry.fused, _row_at(entry.row)), reverse=True)[:limit]
    title = _title(identity, conversation_id)
    results = []
    for entry in sorted(best, key=lambda entry: _row_at(entry.row)):
        user, agent = exchange_sides(entry.row)
        at = _row_at(entry.row)
        results.append({"memory_id": entry.row.id, "conversation_id": conversation_id, "title": title,
                        "at": _iso(at), "date": _iso(at)[:10], "score": round(entry.fused, 3),
                        "similarity": round(entry.similarity, 3), "via": ["conversation"],
                        "passages": [{"speaker": speaker, "text": text}
                                     for speaker, text in (("you", user), ("agent", agent)) if text]})
    logger.info("memory_conversation_search_one", tenant_id=identity.tenant_id, project_id=identity.project_id,
                principal_id=principal, conversation_id=conversation_id, indexed=len(held), results=len(results))
    return {"results": results, "date_range": _window_view(window), "searched": {"candidates": len(held)},
            "older": {"available": False, "searched": False, "refused": None}}


def search_conversations(manager: Any, identity: Any, question: str, *, limit: int = SEARCH_RESULTS,
                         since: Optional[datetime] = None, until: Optional[datetime] = None,
                         exclude_conversation: Optional[str] = None, now: Optional[datetime] = None,
                         include_older: bool = False) -> Dict[str, Any]:
    """Passages from the caller's own conversations in this project that answer ``question``.

    Returns ``results`` (best first: ``memory_id`` of the exchange or
    summary row, ``conversation_id``, ``title``, ``at``,
    ``date``, ``passages`` [{``speaker`` you/agent/summary, ``text``}],
    ``score``, ``via``), ``date_range`` (the window applied, or None) and
    ``searched`` (candidate counts) and ``older``: whether the person has
    shelved conversations here (``available``) and whether the detailed
    search over them ran (``searched``; ``refused`` names the limit that
    stopped it). It runs with ``include_older``, or on its own when nothing
    else answered. ``since`` / ``until`` (UTC when naive)
    are the window when either is given; otherwise the question's date
    phrases are. Raises when the store or the vector search fails, or when
    ``since`` is not before ``until``; an empty ``results`` means nothing
    matched.
    """
    started = time.perf_counter()
    limit = max(1, min(int(limit or SEARCH_RESULTS), SEARCH_MAX_RESULTS))
    found = score_candidates(manager, identity, question, since=since, until=until,
                             exclude_conversation=exclude_conversation, now=now)
    results = _results(found, identity, limit, exclude_conversation)
    principal = str(identity.principal_id)
    mem = manager._scoped_kv_store(identity)
    has_shelved = getattr(mem, "has_shelved_conversations", None)
    older: Dict[str, Any] = {"available": bool(has_shelved is not None and has_shelved(principal)),
                             "searched": False, "refused": None}
    if older["available"] and (include_older or not results):
        older.update(add_older(manager, identity, found, exclude_conversation=exclude_conversation))
        if older["searched"]:
            results = _results(found, identity, limit, exclude_conversation)

    searched = {**found.searched, "scored": len(select_exchanges(found.exchanges, strict=found.strict)),
                "older": bool(older["searched"])}
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    logger.info("memory_conversation_search", tenant_id=identity.tenant_id, project_id=identity.project_id,
                principal_id=principal, results=len(results), date_window=bool(found.window),
                date_strict=found.strict, elapsed_ms=elapsed_ms, older_refused=older.get("refused"),
                older_scanned=older.get("scanned"), **searched)
    return {"results": results, "date_range": _window_view(found.window), "searched": searched, "older": older,
            "elapsed_ms": elapsed_ms}


def _results(found: Candidates, identity: Any, limit: int, exclude_conversation: Optional[str]
             ) -> List[Dict[str, Any]]:
    """The results (step 4): the best exchange of each conversation, then conversations found only by their
    summary."""
    window, terms, entities = found.window, found.terms, found.entities
    selected = select_exchanges(found.exchanges, strict=found.strict)
    results: List[Dict[str, Any]] = []
    for entry in selected[:limit]:
        row = entry.row
        user, agent = exchange_sides(row)
        passages = [{"speaker": speaker, "text": passage}
                    for speaker, side in (("you", user), ("agent", agent))
                    if side and (passage := best_passage(side, terms, entities))]
        at = _row_at(row)
        cid = str(row.conversation_id or "")
        results.append({"memory_id": row.id, "conversation_id": cid, "title": _title(identity, cid),
                        "at": _iso(at), "date": _iso(at)[:10], "passages": passages, "score": round(entry.fused, 3),
                        "similarity": round(entry.similarity, 3), "via": sorted(found.via.get(row.id, set()))})
    # A conversation found only through its summary (its exchanges not indexed) still answers.
    floor = floors()
    principal = str(identity.principal_id)
    answered = {r["conversation_id"] for r in results}
    for memory_id, (conversation_id, similarity) in sorted(found.summary_hits.items(), key=lambda kv: -kv[1][1]):
        if len(results) >= limit or conversation_id in answered or conversation_id == exclude_conversation:
            continue
        summary = found.summaries.get(memory_id)
        if summary is None or summary.principal_id != principal or (
                found.strict and not _in_window(_row_at(summary), window)):
            continue
        fused = W_VECTOR * similarity + W_KEYWORD * keyword_coverage(terms, summary.content)
        if similarity < floor.search_min_similarity and fused < floor.search_min_score:
            continue
        at = _row_at(summary)
        results.append({"memory_id": memory_id, "conversation_id": conversation_id,
                        "title": _title(identity, conversation_id),
                        "at": _iso(at), "date": _iso(at)[:10],
                        "passages": [{"speaker": "summary", "text": best_passage(summary.content, terms, entities)}],
                        "score": round(fused, 3), "similarity": round(similarity, 3), "via": ["summary"]})
        answered.add(conversation_id)
    return results


def _window_view(window: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not window:
        return None
    return {"phrase": window.get("phrase"),
            "start": _iso(window["start"]) if window.get("start") is not None else None,
            "end": _iso(window["end"]) if window.get("end") is not None else None}


def _title(identity: Any, conversation_id: str) -> Optional[str]:
    if not conversation_id:
        return None
    from ..conversations.registry import get_conversation_sync

    entry = get_conversation_sync(str(identity.project_id), str(identity.tenant_id), str(identity.principal_id),
                                  conversation_id)
    title = (entry or {}).get("title")
    return str(title) if title else None


__all__ = [
    "Candidates", "EXCHANGE_TYPE", "SEARCH_RESULTS", "ScoredExchange", "asks_when_said", "best_passage",
    "entity_overlap", "exchange_content", "exchange_id", "exchange_sides", "keyword_coverage", "parse_date_range",
    "query_entities", "score_candidates", "search_conversations", "search_one_conversation", "select_exchanges",
    "write_exchange",
]
