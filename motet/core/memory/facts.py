"""
Motet - Memory facts: the fact record's rules and the turn's facts block

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The rules a fact follows, kept in one place for the memory manager, the
    memory commands and tools, the memories API and the stored-data
    migrations: how a subject and entities are normalized, what a writer
    gets by default (kind, confidence), how a fact is labelled for the
    model (stated, confirmed, project, from a bundle, or inferred and
    unconfirmed), which kinds a bundle may write as a project fact, and
    how the turn's recalled facts are chosen under the budget and rendered
    as one block, when a forget's subject names a stored subject, and when
    a question asks about the past (the block then adds the facts the
    injected ones replaced). A turn's standing instructions (current
    instructions from a trusted source) come first, in their own part of
    the block under their own budget. ``OwnerIndex`` names the indexes a
    turn reads them and the pinned facts from (``PINNED_INDEX``,
    ``INSTRUCTION_INDEX``) and which facts belong in each.
    ``within_retention`` is the policy's age rule for the read filter and
    for the pass that deletes facts by age; a standing instruction is kept
    whatever its age.

    A fact is a ``MemoryItem`` in principal or global scope with a
    ``FactRecord`` (``motet.core.types``). Only ``user_stated``,
    ``user_confirmed`` and ``admin`` facts are presented as true; a
    bundle's project fact is labelled "from <bundle>, project" (its claim,
    and the block's header says so); every other source carries
    "unconfirmed".

Dependencies:
    - motet.core.types: FactRecord, FactKind, FactSource, FactEvidence, MemoryItem
    - motet.core.memory.constants: the turn's fact, pinned and instruction budgets

Usage:
    from motet.core.memory.facts import new_fact_record, select_turn_facts, render_fact_block

    record = new_fact_record(source=FactSource.USER_STATED, kind="profile",
                             subject="The user's home city", created_by="core.memory_store")
    record.subject   # "home city"

    chosen, pinned = select_turn_facts(scored_items, pinned_items)
    block = render_fact_block(chosen, pinned)

    rules = select_instructions(instruction_items)   # the project's first, then the person's
    chosen, pinned = select_turn_facts(scored_items, pinned_items, exclude={r.id for r in rules})
    block = render_fact_block(chosen, pinned, instructions=rules)

    subjects_match("city", "home city")             # True
    asks_about_past("Where did I live before?")     # True
    history = select_history(candidates)             # [(old_fact, successor_id or None), ...]
    block = render_fact_block(chosen, pinned, history)

Notes:
    - Subjects are compared after normalization: lower case, collapsed
      spaces, no surrounding punctuation, and no leading "the", "my",
      "user's", "the user's" or "our". "Home city" and "the user's home
      city" are the same subject; "city" and "home city" are not.
    - The block lists facts without ids (ids cost tokens every turn and are
      internal; forget works by description). Each line has its label and
      the date the fact became true.
    - Token counts are characters / 4, the same estimate the memory
      evaluation reports. A line that does not fit the remaining budget is
      skipped, never cut, and a later shorter line may still fit.
    - ``subjects_match``: equal after normalization, or one subject's words
      contain the other's ("city" and "home city", "favorite fruit" and
      "favourite fruit", "pet" and "pets"). Words drop a possessive "'s" and
      a plural "s", and US spellings of favourite and colour are folded.
    - ``asks_about_past`` is a list of English cues ("before", "used to",
      "previously", "my old ...", "no longer", ...). A question in another
      language gets the current facts only; ``core.memory_recall`` still
      returns replaced ones.
    - A history line is ``- [previously, label, until date] text``,
      indented under the current fact that replaced it when that fact is in
      the block.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from enum import Enum
from operator import attrgetter
from typing import Callable, Iterable, List, NamedTuple, Optional, Sequence, Tuple, Union

from ..types import FactEvidence, FactKind, FactRecord, FactSource, MemoryItem
from .constants import (
    FACT_TOKENS_PER_TURN,
    FACTS_PER_TURN,
    HISTORY_FACTS_PER_TURN,
    HISTORY_TOKENS_PER_TURN,
    INSTRUCTION_TOKENS_PER_TURN,
    INSTRUCTIONS_PER_TURN,
    PINNED_FACTS_PER_TURN,
    PINNED_TOKENS_PER_TURN,
    PRINCIPAL_INSTRUCTIONS_INDEX,
    PRINCIPAL_PINNED_FACTS_INDEX,
    PROJECT_INSTRUCTIONS_INDEX,
    PROJECT_PINNED_FACTS_INDEX,
)

FACT_MEMORY_TYPE = "fact"
FACT_STATE_CURRENT = "current"
FACT_STATE_SUPERSEDED = "superseded"
FACT_STATE_HELD = "held"


class OwnerIndex(NamedTuple):
    """Facts every turn of their owner gets, whatever the question: a principal's index and the project's."""

    principal: str
    project: str
    belongs: Callable[[FactRecord], bool]

    def name(self, item: MemoryItem) -> Optional[str]:
        """This index of a fact's owner (its principal, or the project); None for a row with no owner."""
        if item.scope_type == "global":
            return self.project
        if item.scope_type == "principal" and item.principal_id:
            return self.principal.format(principal_id=item.principal_id)
        return None


#: Current pinned facts from a trusted source.
PINNED_INDEX = OwnerIndex(PRINCIPAL_PINNED_FACTS_INDEX, PROJECT_PINNED_FACTS_INDEX, attrgetter("standing_pin"))
#: Standing instructions: current instructions from a trusted source.
INSTRUCTION_INDEX = OwnerIndex(PRINCIPAL_INSTRUCTIONS_INDEX, PROJECT_INSTRUCTIONS_INDEX,
                               attrgetter("standing_instruction"))
OWNER_INDEXES = (PINNED_INDEX, INSTRUCTION_INDEX)


class InstructionState(str, Enum):
    """Whether every turn of its owner applies a current instruction (the Memory panel's mark)."""

    #: A standing instruction within the turn's budget: every turn gets it.
    APPLIED = "applied"
    #: A standing instruction the budget leaves out: newer ones fill it.
    OVER_LIMIT = "over_limit"
    #: Inferred or from a tool result: never applied until the person confirms it.
    UNCONFIRMED = "unconfirmed"
    #: The memory policy keeps no instruction here (memory off, or its kinds).
    OFF = "off"

#: Every ``fact_state`` a fact's vector row can hold; other rows (summaries, exchanges) hold ``none``.
FACT_ROW_STATES = (FACT_STATE_CURRENT, FACT_STATE_SUPERSEDED, FACT_STATE_HELD)

TRUSTED_FACT_SOURCES = frozenset({FactSource.USER_STATED, FactSource.USER_CONFIRMED, FactSource.ADMIN})

# Sources a command, tool or bundle may write. ``admin`` comes only from the
# memories API's project-fact route (an organization admin in Manage).
WRITABLE_FACT_SOURCES = frozenset(
    {FactSource.USER_STATED, FactSource.USER_CONFIRMED, FactSource.INFERRED, FactSource.TOOL_RESULT}
)

FACT_BLOCK_HEADER = (
    "What you know about this user and project, from memory (\"you\" in a line is the user). "
    "Lines marked unconfirmed were inferred: do not state them as fact."
)
#: The header of the block's first part, the turn's standing instructions. Measured on Claude Haiku 5.5
#: (G240): without the last two sentences "short answers" stayed near 180 words on a many-part question.
INSTRUCTION_BLOCK_HEADER = (
    "How this user wants you to work, from memory (\"you\" in a line is the user). "
    "Follow every line in this answer, unless the user asks otherwise now. "
    "Short answers give only what the question needs, not every point you could make."
)
#: Added to it when a project instruction is among them.
INSTRUCTION_BLOCK_PROJECT_NOTE = "Lines marked project are set by the organization."
#: Added to the header when a bundle's project fact is in the block.
FACT_BLOCK_BUNDLE_NOTE = (
    "Lines marked \"from <name>, project\" were written by that app for the project: "
    "they are its claim, not the organization's word."
)

# The kinds a bundle may write as a project fact. A standing instruction to
# every member's agent, or a soft one (a preference: "we prefer formal
# replies"), stays with the admin.
BUNDLE_PROJECT_FACT_KINDS = frozenset({FactKind.KNOWLEDGE, FactKind.EVENT, FactKind.PLAN, FactKind.PROFILE})

_SUBJECT_LEADS = ("the user's ", "the users ", "user's ", "users ", "the ", "my ", "our ", "your ")
_SPACES = re.compile(r"\s+")
_EDGE_PUNCT = " \t\n\r.,;:!?\"'()[]{}"
_SUBJECT_WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
_US_SPELLINGS = {"favorite": "favourite", "favorites": "favourites", "color": "colour", "colors": "colours"}

# English cues that a question is about how things were, not how they are.
_PAST_CUES = re.compile(
    r"\b(?:before|previous(?:ly)?|prior|earlier|former(?:ly)?|old|used to|use to|originally|at first|"
    r"back (?:then|when)|in the past|any ?more|no longer|still|(?:have|had) i always|moved from|"
    r"switched from|changed from|until|ago|last (?:year|month|week|time)|"
    r"(?:where|what|which|who|how) (?:was|were) (?:i|my|we|our)|"
    r"(?:where|what|which|who|how) did (?:i|we) (?:use|live|work|have|go|drink|eat|own|drive|study|play))\b",
    re.IGNORECASE,
)

# Memory types (as callers named them before kinds) and the kind they mean.
_KIND_BY_TYPE = {
    "user_preference": FactKind.PREFERENCE,
    "preference": FactKind.PREFERENCE,
    "user_profile": FactKind.PROFILE,
    "profile": FactKind.PROFILE,
    "instruction": FactKind.INSTRUCTION,
    "user_instruction": FactKind.INSTRUCTION,
    "plan": FactKind.PLAN,
    "event": FactKind.EVENT,
}


def normalize_subject(subject: Optional[str]) -> Optional[str]:
    """``subject`` in the form facts are compared by; None when blank."""
    text = _SPACES.sub(" ", str(subject or "").lower()).strip(_EDGE_PUNCT)
    changed = True
    while changed and text:
        changed = False
        for lead in _SUBJECT_LEADS:
            if text.startswith(lead):
                text = text[len(lead):].strip(_EDGE_PUNCT)
                changed = True
    return text or None


def _subject_words(subject: Optional[str]) -> frozenset:
    """A normalized subject's words, without possessives or plurals, US spellings folded."""
    words = set()
    for word in _SUBJECT_WORD.findall(normalize_subject(subject) or ""):
        word = _US_SPELLINGS.get(word, word)
        if word.endswith("'s"):
            word = word[:-2]
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        words.add(word)
    return frozenset(words)


def subjects_match(given: Optional[str], stored: Optional[str]) -> bool:
    """True when ``given`` names ``stored``: the same subject, or one's words contain the other's."""
    a, b = normalize_subject(given), normalize_subject(stored)
    if not a or not b:
        return False
    if a == b:
        return True
    wa, wb = _subject_words(a), _subject_words(b)
    return bool(wa) and bool(wb) and (wa <= wb or wb <= wa)


def asks_about_past(text: Optional[str]) -> bool:
    """True when ``text`` asks how things were ("Where did I live before?"), from English cues."""
    return bool(_PAST_CUES.search(str(text or "")))


def normalize_entities(entities: Optional[Iterable[str]]) -> List[str]:
    """Entity names lower-cased, trimmed and de-duplicated, in order."""
    out: List[str] = []
    for raw in entities or []:
        name = _SPACES.sub(" ", str(raw or "").lower()).strip(_EDGE_PUNCT)
        if name and name not in out:
            out.append(name)
    return out


def normalize_text(text: str) -> str:
    """A fact's text as duplicates are compared: lower case, collapsed spaces, no final punctuation."""
    return _SPACES.sub(" ", str(text or "").lower()).strip(_EDGE_PUNCT)


def kind_for_type(memory_type: Optional[str]) -> FactKind:
    """The kind a memory type names (``user_preference`` is a preference); knowledge otherwise."""
    return _KIND_BY_TYPE.get(str(memory_type or "").strip().lower(), FactKind.KNOWLEDGE)


def default_confidence(source: FactSource) -> float:
    """1.0 for what a person or admin said; less for what a bundle wrote, was inferred or read from a tool."""
    if source in TRUSTED_FACT_SOURCES:
        return 1.0
    if source in (FactSource.TOOL_RESULT, FactSource.BUNDLE):
        return 0.7
    return 0.6


def coerce_source(source: Union[str, FactSource, None], *, default: FactSource) -> FactSource:
    """``source`` as a ``FactSource``; ``default`` when unset. ValueError for an unknown one."""
    if source is None or source == "":
        return default
    if isinstance(source, FactSource):
        return source
    try:
        return FactSource(str(source).strip().lower())
    except ValueError as exc:
        allowed = ", ".join(s.value for s in FactSource)
        raise ValueError(f"Unknown fact source {source!r}; one of {allowed}") from exc


def coerce_kind(kind: Union[str, FactKind, None], *, default: FactKind = FactKind.KNOWLEDGE) -> FactKind:
    """``kind`` as a ``FactKind``; ``default`` when unset. ValueError for an unknown one."""
    if kind is None or kind == "":
        return default
    if isinstance(kind, FactKind):
        return kind
    try:
        return FactKind(str(kind).strip().lower())
    except ValueError as exc:
        allowed = ", ".join(k.value for k in FactKind)
        raise ValueError(f"Unknown fact kind {kind!r}; one of {allowed}") from exc


def new_fact_record(
    *,
    source: Union[str, FactSource],
    kind: Union[str, FactKind, None] = None,
    subject: Optional[str] = None,
    entities: Optional[Iterable[str]] = None,
    evidence: Optional[FactEvidence] = None,
    confidence: Optional[float] = None,
    created_by: str = "",
    pinned: Optional[bool] = None,
    valid_from: Optional[datetime] = None,
    safety_critical: bool = False,
) -> FactRecord:
    """A current fact record with normalized subject and entities and the source's defaults.

    ``pinned=True`` is a pin the writer asked for (``pinned_explicitly``);
    ``pinned=False`` keeps the fact unpinned. With ``pinned`` unset, a
    ``safety_critical`` fact (an allergy, or a dietary restriction kept for
    a health or religious reason) is pinned, and so is a profile fact the
    person stated, confirmed or an admin wrote (an automatic pin); nothing
    else is.
    """
    src = coerce_source(source, default=FactSource.INFERRED)
    knd = coerce_kind(kind)
    explicit = pinned is True
    if pinned is None:
        pinned = bool(safety_critical) or (knd == FactKind.PROFILE and src in TRUSTED_FACT_SOURCES)
    record = FactRecord(
        kind=knd,
        source=src,
        subject=normalize_subject(subject),
        entities=normalize_entities(entities),
        evidence=evidence,
        confidence=default_confidence(src) if confidence is None else float(confidence),
        created_by=str(created_by or ""),
        pinned=bool(pinned),
        pinned_explicitly=explicit,
        safety_critical=bool(safety_critical),
    )
    if valid_from is not None:
        record.valid_from = valid_from if valid_from.tzinfo else valid_from.replace(tzinfo=timezone.utc)
    return record


def is_fact(item: MemoryItem) -> bool:
    """True for a row with a fact record."""
    return getattr(item, "fact", None) is not None


def fact_state(record: Optional[FactRecord]) -> str:
    """``current``, ``held`` (contradicts a current fact, awaiting review) or ``superseded`` (the vector row's ``fact_state``)."""
    if record is not None and record.current:
        return FACT_STATE_CURRENT
    if record is not None and record.held:
        return FACT_STATE_HELD
    return FACT_STATE_SUPERSEDED


def require_fact(item: MemoryItem) -> FactRecord:
    """``item``'s fact record. Raises ``ValueError`` for a row without one: every fact row has it."""
    if item.fact is None:
        raise ValueError(f"Memory {item.id} has no fact record")
    return item.fact


def kept_whatever_its_age(item: MemoryItem) -> bool:
    """True for a standing instruction: retention neither hides it from a turn nor deletes it."""
    return item.fact is not None and item.fact.kind == FactKind.INSTRUCTION


def within_retention(item: MemoryItem, retention_days: Optional[int], *, now: Optional[datetime] = None) -> bool:
    """True when ``item`` was stored within ``retention_days`` (always, with no retention, and for an instruction).

    The read filter (a turn, extraction) and the deleting pass
    (``motet.core.memory.retention``) both ask this, so a fact a turn no
    longer sees is the fact the pass deletes.
    """
    if not retention_days or kept_whatever_its_age(item):
        return True
    moment = now or datetime.now(timezone.utc)
    return item.created_at >= moment - timedelta(days=int(retention_days))


def trust_label(item: MemoryItem) -> str:
    """How the model should read a fact: stated, confirmed, project, from a bundle, or unconfirmed.

    A bundle's project fact reads "from <bundle>, project", never
    "project": it is that bundle's claim, not the organization's word.
    """
    record = require_fact(item)
    if record.source == FactSource.USER_STATED:
        return "stated"
    if record.source == FactSource.USER_CONFIRMED:
        return "confirmed"
    if record.source == FactSource.ADMIN:
        return "project" if item.scope_type == "global" else "admin"
    if record.source == FactSource.BUNDLE:
        if not record.bundle_id:
            raise ValueError(f"Bundle fact {item.id} names no bundle")
        return f"from {record.bundle_id}, project"
    if record.source == FactSource.TOOL_RESULT:
        return "from a tool, unconfirmed"
    return "inferred, unconfirmed"


def fact_line(item: MemoryItem) -> str:
    """One line of the facts block: ``- [label date] text``.

    Raises ``ValueError`` for a fact without text: recall rehydrates every
    fact from KV, so an empty one is a bug, not a memory.
    """
    date = require_fact(item).valid_from.date().isoformat()
    text = " ".join((item.content or "").split())
    if not text:
        raise ValueError(f"Recalled fact {item.id} has no content")
    return f"- [{trust_label(item)} {date}] {text}".replace(" ]", "]")


def history_line(item: MemoryItem, *, nested: bool = False) -> str:
    """A replaced fact as one line: ``- [previously, label, until date] text``, indented when ``nested``."""
    until = require_fact(item).valid_to
    date = until.date().isoformat() if until is not None else ""
    text = " ".join((item.content or "").split())
    if not text:
        raise ValueError(f"Recalled fact {item.id} has no content")
    label = f"previously, {trust_label(item)}" + (f", until {date}" if date else "")
    return f"{'  ' if nested else ''}- [{label}] {text}"


def select_history(
    candidates: Sequence[Tuple[MemoryItem, Optional[str]]],
    *,
    limit: int = HISTORY_FACTS_PER_TURN,
    token_budget: int = HISTORY_TOKENS_PER_TURN,
) -> List[Tuple[MemoryItem, Optional[str]]]:
    """The replaced facts a question about the past adds, in order, within their own budget.

    Each candidate is ``(fact, successor_id)``: the id of the injected fact
    it is listed under, or None for a line of its own. A fact is taken
    once; a line that does not fit is skipped, never cut.
    """
    chosen: List[Tuple[MemoryItem, Optional[str]]] = []
    seen: set = set()
    used = 0
    for item, parent in candidates:
        if len(chosen) >= limit:
            break
        if item.id in seen:
            continue
        cost = estimate_tokens(history_line(item, nested=parent is not None))
        if used + cost > token_budget:
            continue
        chosen.append((item, parent))
        seen.add(item.id)
        used += cost
    return chosen


_BE_FORMS = {"is": "are", "was": "were", "has": "have", "does": "do", "isn't": "aren't", "wasn't": "weren't",
             "hasn't": "haven't", "doesn't": "don't", "is not": "are not", "was not": "were not",
             "has not": "have not", "does not": "do not"}
_ADVERBS = frozenset({"always", "never", "usually", "often", "sometimes", "rarely", "also", "still", "now",
                      "currently", "really", "mostly", "generally", "typically", "only", "just", "recently"})
_LEADING_USER = re.compile(r"^\s*(?:the\s+)?user\b(?P<poss>'s|s'|’s)?\s*", re.IGNORECASE)
_INNER_USER_POSS = re.compile(r"\bthe user(?:'s|’s)\b", re.IGNORECASE)
_INNER_USER = re.compile(r"\bthe user\b", re.IGNORECASE)
#: A fact the person wrote about themselves: it starts with I, I'm, my, mine or me ("I want short answers").
_FIRST_PERSON_LEAD = re.compile(r"^\s*(?:i(?:['’](?:m|ve|d|ll))?|my|mine|me)(?![\w'’])", re.IGNORECASE)
#: Their first-person words as the person reads them back, longest first (``_FIRST_PERSON``). Contractions
#: are spelt out as extraction writes them ("I'm vegetarian" and "You are vegetarian" are one fact);
#: "I'd" stays "you'd" (would or had).
_FIRST_TO_SECOND = {"i wasn't": "you weren't", "i was not": "you were not", "i was": "you were", "i am": "you are",
                    "i'm": "you are", "i've": "you have", "i'd": "you'd", "i'll": "you will", "i": "you",
                    "myself": "yourself", "mine": "yours", "my": "your", "me": "you"}
_FIRST_PERSON = re.compile(
    r"(?<![\w'’])(" + "|".join(re.escape(k).replace("'", "['’]").replace("\\ ", r"\s+")
                               for k in _FIRST_TO_SECOND) + r")(?![\w'’])",
    re.IGNORECASE,
)


def _base_verb(word: str) -> str:
    """A third-person verb as it reads after "you": lives -> live, watches -> watch, studies -> study."""
    lower = word.lower()
    if lower in _BE_FORMS:
        return _BE_FORMS[lower]
    if lower in ("focuses", "biases", "canvases"):
        return word[:-2]
    if len(lower) > 3 and lower.endswith("ies"):
        return word[:-3] + "y"
    if lower.endswith(("ches", "shes", "sses", "xes", "zzes", "oes")):
        return word[:-2]
    if len(lower) > 2 and lower.endswith("s") and not lower.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _conjoined_verbs(words: List[str]) -> List[str]:
    """A second verb of the same subject turned around too: "... and never eats meat" -> "... and never eat meat".

    Only after "and" / "but" with an adverb before the verb, or a verb
    ending in "es" ("carries", "watches"), so "cats and dogs" stays.
    """
    out = list(words)
    for i, word in enumerate(out[:-1]):
        if word.lower() not in ("and", "but"):
            continue
        j = i + 1
        while j < len(out) and out[j].lower() in _ADVERBS:
            j += 1
        if j >= len(out) - 1 and j == i + 1:
            continue
        if j < len(out) and (j > i + 1 or out[j].lower().endswith("es")) and out[j].lower().endswith("s"):
            out[j] = _base_verb(out[j])
    return out


def _second_person(match: "re.Match[str]") -> str:
    key = " ".join(match.group(0).replace("’", "'").lower().split())
    return _FIRST_TO_SECOND[key]


def as_person_reads(text: str) -> str:
    """A fact as the person reads it in their memory: "The user lives in Lisbon" -> "You live in Lisbon".

    Facts are written to the person (second person). Writers are asked
    for that; this turns the common third-person forms around ("The
    user's ..." -> "Your ...", "The user <verb>s" -> "You <verb>", "the
    user" elsewhere -> "you"), and a sentence the person wrote about
    themselves, one that starts with I, I'm, my or me, into the second
    person throughout ("I'm vegetarian" -> "You are vegetarian", "My
    sister lends me her car" -> "Your sister lends you her car"). Any
    other sentence is unchanged, first-person words in it included (a
    quote, "Call me Sam").
    """
    raw = " ".join(str(text or "").split())
    if not raw:
        return raw
    if _FIRST_PERSON_LEAD.match(raw):
        out = _FIRST_PERSON.sub(_second_person, raw)
        return out[:1].upper() + out[1:]
    match = _LEADING_USER.match(raw)
    out = raw
    if match:
        rest = raw[match.end():]
        if match.group("poss"):
            out = "Your " + rest
        else:
            words = rest.split(" ")
            lead: List[str] = []
            while words and words[0].lower() in _ADVERBS:
                lead.append(words.pop(0))
            if len(words) >= 2 and f"{words[0]} {words[1]}".lower() in _BE_FORMS:
                verb = [_BE_FORMS[f"{words[0]} {words[1]}".lower()]]
                words = words[2:]
            elif words and words[0]:
                verb = [_base_verb(words[0])]
                words = words[1:]
            else:
                verb = []
            out = " ".join(["You", *lead, *verb, *_conjoined_verbs(words)]).strip()
    out = _INNER_USER_POSS.sub("your", out)
    out = _INNER_USER.sub("you", out)
    return out[:1].upper() + out[1:]


def estimate_tokens(text: str) -> int:
    """Characters / 4, rounded up (the memory evaluation's estimate)."""
    return int(math.ceil(len(text or "") / 4.0))


def _fill(items: Sequence[MemoryItem], *, limit: int, tokens: int, skip: set) -> List[MemoryItem]:
    chosen: List[MemoryItem] = []
    used = 0
    for item in items:
        if len(chosen) >= limit:
            break
        if item.id in skip:
            continue
        cost = estimate_tokens(fact_line(item))
        if used + cost > tokens:
            continue
        chosen.append(item)
        skip.add(item.id)
        used += cost
    return chosen


def pin_order(item: MemoryItem) -> Tuple[int, float]:
    """The sort key of a pinned fact in the turn: safety-critical, then explicitly pinned, then automatic; newest first."""
    record = require_fact(item)
    group = 0 if record.safety_critical else 1 if record.pinned_explicitly else 2
    return group, _newest_first(item)


def instruction_order(item: MemoryItem) -> Tuple[int, float]:
    """The sort key of a standing instruction in the turn: the project's, then the person's; newest first."""
    return (0 if item.scope_type == "global" else 1), _newest_first(item)


def _newest_first(item: MemoryItem) -> float:
    created = item.created_at if item.created_at.tzinfo else item.created_at.replace(tzinfo=timezone.utc)
    return -created.timestamp()


def select_instructions(
    instructions: Sequence[MemoryItem],
    *,
    limit: int = INSTRUCTIONS_PER_TURN,
    token_budget: int = INSTRUCTION_TOKENS_PER_TURN,
) -> List[MemoryItem]:
    """The standing instructions the turn injects, the project's then the person's, newest first, within budget."""
    return _fill(sorted(instructions, key=instruction_order), limit=limit, tokens=token_budget, skip=set())


def select_turn_facts(
    scored: Sequence[MemoryItem],
    pinned: Sequence[MemoryItem] = (),
    *,
    limit: int = FACTS_PER_TURN,
    token_budget: int = FACT_TOKENS_PER_TURN,
    pinned_limit: int = PINNED_FACTS_PER_TURN,
    pinned_token_budget: int = PINNED_TOKENS_PER_TURN,
    exclude: Iterable[str] = (),
) -> Tuple[List[MemoryItem], List[MemoryItem]]:
    """The recalled facts (best first) and the pinned facts the turn injects, each within its budget.

    A pinned fact that recall also found counts once, among the recalled.
    ``exclude`` (the turn's instructions) is never counted again here.
    """
    seen: set = set(exclude)
    chosen = _fill(scored, limit=limit, tokens=token_budget, skip=seen)
    pinned_chosen = _fill(pinned, limit=pinned_limit, tokens=pinned_token_budget, skip=seen)
    return chosen, pinned_chosen


def render_fact_block(
    recalled: Sequence[MemoryItem],
    pinned: Sequence[MemoryItem] = (),
    history: Sequence[Tuple[MemoryItem, Optional[str]]] = (),
    *,
    instructions: Sequence[MemoryItem] = (),
) -> str:
    """The memory block (the turn's instructions, then its facts), or "" when there is nothing to inject.

    ``history`` (from ``select_history``) adds replaced facts: each under
    the injected fact named as its successor, the rest after the facts.
    ``instructions`` (from ``select_instructions``) come first, in their
    own part with their own header.
    """
    parts = [part for part in (_instruction_part(instructions), _fact_part(recalled, pinned, history)) if part]
    return "\n\n".join(parts)


def _instruction_part(instructions: Sequence[MemoryItem]) -> str:
    if not instructions:
        return ""
    header = INSTRUCTION_BLOCK_HEADER
    if any(item.scope_type == "global" for item in instructions):
        header += " " + INSTRUCTION_BLOCK_PROJECT_NOTE
    return header + "\n" + "\n".join(fact_line(item) for item in instructions)


def _fact_part(
    recalled: Sequence[MemoryItem],
    pinned: Sequence[MemoryItem],
    history: Sequence[Tuple[MemoryItem, Optional[str]]],
) -> str:
    shown = [*recalled, *pinned]
    shown_ids = {item.id for item in shown}
    under: dict = {}
    loose: List[MemoryItem] = []
    for item, parent in history:
        if parent in shown_ids:
            under.setdefault(parent, []).append(item)
        else:
            loose.append(item)
    lines: List[str] = []
    for item in shown:
        lines.append(fact_line(item))
        lines.extend(history_line(old, nested=True) for old in under.get(item.id, []))
    lines.extend(history_line(old) for old in loose)
    if not lines:
        return ""
    header = FACT_BLOCK_HEADER
    if any(require_fact(item).source == FactSource.BUNDLE for item in [*shown, *(old for old, _ in history)]):
        header += " " + FACT_BLOCK_BUNDLE_NOTE
    return header + "\n" + "\n".join(lines)


__all__ = [
    "BUNDLE_PROJECT_FACT_KINDS",
    "FACT_BLOCK_BUNDLE_NOTE",
    "FACT_BLOCK_HEADER",
    "INSTRUCTION_BLOCK_HEADER",
    "INSTRUCTION_INDEX",
    "InstructionState",
    "OWNER_INDEXES",
    "OwnerIndex",
    "PINNED_INDEX",
    "INSTRUCTION_BLOCK_PROJECT_NOTE",
    "instruction_order",
    "select_instructions",
    "asks_about_past",
    "pin_order",
    "history_line",
    "select_history",
    "subjects_match",
    "FACT_MEMORY_TYPE",
    "FACT_STATE_CURRENT",
    "FACT_STATE_HELD",
    "FACT_STATE_SUPERSEDED",
    "FACT_ROW_STATES",
    "as_person_reads",
    "TRUSTED_FACT_SOURCES",
    "WRITABLE_FACT_SOURCES",
    "coerce_kind",
    "coerce_source",
    "default_confidence",
    "estimate_tokens",
    "fact_line",
    "fact_state",
    "is_fact",
    "kind_for_type",
    "new_fact_record",
    "normalize_entities",
    "normalize_subject",
    "normalize_text",
    "render_fact_block",
    "require_fact",
    "select_turn_facts",
    "trust_label",
    "kept_whatever_its_age",
    "within_retention",
]
