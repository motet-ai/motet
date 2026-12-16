"""
Motet - Conversation summaries: written when a conversation goes quiet, cleaned when a fact is forgotten

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    One short summary per conversation, written (or refreshed) after the
    conversation has been quiet for the policy's ``summary_quiet_minutes``:

    - **When.** Each completed turn whose user text is not trivial puts its
      conversation in the tenant's due set ``{tenant}:memory:summary_due``
      (score: the time it becomes quiet); a later turn pushes it back, a
      trivial one ("thanks") only when the conversation is already there,
      so a conversation of greetings is never due. Due conversations are taken
      by the person's own next turn on a seat that is awake
      (``take_due(principal=…)``, at most ``PIGGYBACK_PER_TURN``), and by
      the platform's pass (``imf.memory.summaries``) once they are
      ``FALLBACK_GRACE_SECONDS`` past due, so a seat is woken for a summary
      only when no turn of that person came by.
    - **Whether.** A summary is the conversation's gist beyond any one
      exchange, which has its own vector. ``run_summary`` writes a first
      summary only when the conversation has at least
      ``FIRST_SUMMARY_EXCHANGES`` exchanges whose user text is not trivial
      (else ``too_short``), and refreshes one only when the exchanges after
      it hold at least ``REFRESH_NEW_CHARS`` characters as the summarizer
      reads them (else ``too_little_new``). Neither skip calls the model.
    - **What.** ``core.memory_summarize`` reads the conversation's
      transcript (user and assistant messages) and the person's facts
      learned in it, and one call to the extraction model returns at most
      ``MAX_SENTENCES`` sentences, each naming the facts it states. A
      refresh sends the stored summary's sentences and only the turns after
      it, so the summary keeps the whole conversation's gist however long
      it grows. The
      summary is a conversation-scope ``summary`` row
      (``summary_id(conversation)``, so a refresh replaces it), sealed like
      every memory row, its sentences and their fact ids in the sealed
      row's metadata, ``summarized_at`` the time of the newest turn it
      covers, and vector-indexed (embedding only) for search with
      the conversation's episodes. Long-term recall never returns it.
    - **Read.** ``read_summary`` is the conversation's summary for its
      owner: one row by id, decrypted, as ``text``, ``sentences`` (each
      with the ids of the facts it states) and ``summarized_at`` (the
      newest turn it covers); None
      when there is none. ``core.conversation_get`` returns it, and
      conversation search finds conversations by it.
    - **Forget.** ``forget_fact_summaries`` removes, from the summaries of
      the conversations a forgotten fact came from, every sentence that
      names the fact or states it (its distinctive words, at
      ``STATES_FACT_COVERAGE``); a summary left empty is deleted.

Dependencies:
    - motet.core.memory.facts: second-person text, normalization
    - motet.core.types: MemoryItem, MemoryScopeType, Message, OutputContract
    - motet.core.distributed.tenant_keys: the due set's key
    - motet.core.models.adapters.provider_errors: ``model_call_failure`` (code, message, retryable)

Usage:
    from motet.core.memory.summaries import schedule_summary, take_due, run_summary

    schedule_summary(redis, "acme", project_id="default", principal_id="u1", conversation_id="c1",
                     agent_id="core.default", quiet_minutes=30)
    schedule_summary(redis, "acme", project_id="default", principal_id="u1", conversation_id="c1",
                     agent_id="core.default", quiet_minutes=30, push_back_only=True)   # a trivial turn
    due = take_due(redis, "acme", principal_id="u1", project_id="default", limit=2)
    report = run_summary(manager, identity, "c1", turns, call_model=call)   # turns: [(created_at, Message)]
    summary = read_summary(mem, "u1", "c1")   # {"text", "sentences", "summarized_at"} or None

Notes:
    - The due set is working state: if Valkey loses it, the conversations
      it held are summarized after their next turn.
    - Summaries are written to the person ("You planned a trip to Porto")
      and never become facts.
    - Every ``run_summary`` return logs one ``memory_summary_done`` line
      with its ``outcome``; a failed model call is ``model_failed`` and
      logs ``memory_extraction_failed`` (``work="summary"``). The
      conversation is summarized again after its next turn.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import structlog

from motet.core.distributed.tenant_keys import tenant_key

from ..types import MemoryItem, MemoryScopeType, Message, OutputContract
from .facts import as_person_reads, require_fact

logger = structlog.get_logger(__name__)

SUMMARY_TYPE = "summary"
SUMMARIZER = "core.memory_summarize"
MAX_SENTENCES = 5
TRANSCRIPT_CHARS = 8000
MESSAGE_CHARS = 1200
PIGGYBACK_PER_TURN = 2
#: Exchanges with a user text that is not trivial a conversation needs before its first summary: one exchange is
#: its own vector in conversation search, so its summary would add nothing.
FIRST_SUMMARY_EXCHANGES = 2
#: Characters (as the summarizer reads them, trivial exchanges left out) the turns after a summary must hold before
#: it is refreshed: about a third of what one summary call reads (``TRANSCRIPT_CHARS``).
REFRESH_NEW_CHARS = 3000
FALLBACK_GRACE_SECONDS = 3600
STATES_FACT_COVERAGE = 0.75
_NAMESPACE = uuid.UUID("8a3f1c2e-5b6d-4e7f-9a0b-2c3d4e5f6a7b")
_WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
_STOP = frozenset({"the", "and", "for", "with", "from", "that", "this", "into", "about", "a", "an", "of", "to",
                   "in", "on", "or", "you", "your", "yours", "are", "is", "was", "were", "be", "been", "have",
                   "has", "had", "do", "does", "did", "user", "user's", "at", "by", "it", "its", "as", "now",
                   "i", "my", "me", "we", "our", "they", "their", "not", "no"})

SYSTEM_PROMPT = """Summarize a conversation for the person's memory, so a later conversation can recall what it \
was about. Write at most 5 short sentences, addressed to the person in the second person ("You asked for…", "You \
decided…"); never write "The user". Keep what was decided, planned or learned; leave out greetings and filler. \
For each sentence list the refs of the stored facts it states (from `facts`), or an empty list. Never add \
anything the transcript does not say. When `previous_summary` is given, it summarizes the conversation's earlier \
turns and `transcript` holds only the turns after them: write one summary of the whole conversation, keeping what \
still holds from `previous_summary` and adding what the new turns decided, planned or learned."""

SUMMARY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "sentences": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"text": {"type": "string"}, "facts": {"type": "array", "items": {"type": "string"}}},
                "required": ["text", "facts"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["sentences"],
    "additionalProperties": False,
}


def summary_id(conversation_id: str) -> str:
    """The summary row's id: one per conversation, so a refresh replaces it."""
    return str(uuid.uuid5(_NAMESPACE, f"summary|{conversation_id}"))


def due_key(tenant_id: str) -> str:
    """``{tenant}:memory:summary_due``: conversations waiting for a summary, scored by when they go quiet."""
    return tenant_key(tenant_id, "memory:summary_due")


@dataclass(frozen=True)
class DueSummary:
    """A conversation whose summary is due."""

    project_id: str
    principal_id: str
    conversation_id: str
    agent_id: str = ""
    due_at: float = 0.0

    def member(self) -> str:
        return json.dumps([self.project_id, self.principal_id, self.conversation_id, self.agent_id],
                          separators=(",", ":"))

    @classmethod
    def from_member(cls, raw: Any, score: float = 0.0) -> Optional["DueSummary"]:
        from motet.core.utils.redis_decode import redis_text

        try:
            project_id, principal_id, conversation_id, agent_id = json.loads(redis_text(raw))
        except (ValueError, TypeError):
            return None
        return cls(str(project_id), str(principal_id), str(conversation_id), str(agent_id or ""), float(score))


def schedule_summary(redis: Any, tenant_id: str, *, project_id: str, principal_id: str, conversation_id: str,
                     agent_id: Optional[str], quiet_minutes: int, now: Optional[float] = None,
                     push_back_only: bool = False) -> None:
    """Put (or push back) a conversation in the due set: its summary is due ``quiet_minutes`` after this turn.

    ``push_back_only`` (a trivial turn) moves a conversation already in the
    set and adds none, so a conversation of greetings is never due.
    """
    entry = DueSummary(project_id, principal_id, conversation_id, str(agent_id or ""))
    due = (now if now is not None else time.time()) + int(quiet_minutes) * 60
    if push_back_only:
        redis.zadd(due_key(tenant_id), {entry.member(): due}, xx=True)
    else:
        redis.zadd(due_key(tenant_id), {entry.member(): due})


def take_due(redis: Any, tenant_id: str, *, limit: int, now: Optional[float] = None,
             principal_id: Optional[str] = None, project_id: Optional[str] = None,
             grace_seconds: float = 0.0, exclude: Iterable[str] = ()) -> List[DueSummary]:
    """Claim up to ``limit`` due conversations (removed from the set; only the caller that removes one runs it).

    ``principal_id`` / ``project_id`` keep that person's own (a seat's
    turn takes only its person's); ``grace_seconds`` takes only those that
    long past due (the platform's fallback).
    """
    cutoff = (now if now is not None else time.time()) - grace_seconds
    key = due_key(tenant_id)
    raw = redis.zrangebyscore(key, "-inf", cutoff, start=0, num=max(limit * 10, 20)) or []
    skip = set(exclude)
    taken: List[DueSummary] = []
    for member in raw:
        entry = DueSummary.from_member(member)
        if entry is None:
            redis.zrem(key, member)
            continue
        if principal_id and entry.principal_id != principal_id:
            continue
        if project_id and entry.project_id != project_id:
            continue
        if entry.conversation_id in skip:
            continue
        if int(redis.zrem(key, member) or 0) != 1:
            continue  # another taker claimed it
        taken.append(entry)
        if len(taken) >= limit:
            break
    return taken


def forget_conversation(redis: Any, tenant_id: str, *, project_id: str, principal_id: str,
                        conversation_id: str) -> None:
    """Drop a conversation from the due set (its delete, or "don't remember this chat")."""
    key = due_key(tenant_id)
    for member in redis.zrange(key, 0, -1) or []:
        entry = DueSummary.from_member(member)
        if entry and (entry.project_id, entry.principal_id, entry.conversation_id) == (
                project_id, principal_id, conversation_id):
            redis.zrem(key, member)


# ---------------------------------------------------------------------------
# Writing a summary
# ---------------------------------------------------------------------------


@dataclass
class SummaryReport:
    """What one summary run did (ids and counts, never text)."""

    outcome: str = "nothing"
    sentences: int = 0
    summary_id: str = ""
    cost_usd: Optional[float] = None
    error: str = ""
    error_code: str = ""
    retryable: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {"outcome": self.outcome, "sentences": self.sentences, "summary_id": self.summary_id,
                "cost_usd": self.cost_usd, "error": self.error, "error_code": self.error_code,
                "retryable": self.retryable}


def transcript_text(history: Sequence[Any]) -> str:
    """User and assistant messages as ``User: …`` / ``Assistant: …`` lines, the newest kept within the budget."""
    lines: List[str] = []
    for msg in history:
        role = getattr(msg, "role", None) or (msg.get("role") if isinstance(msg, dict) else None)
        content = getattr(msg, "content", None) if not isinstance(msg, dict) else msg.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
            continue
        text = " ".join(content.split())
        if len(text) > MESSAGE_CHARS:
            text = text[: MESSAGE_CHARS - 1] + "…"
        lines.append(f"{'User' if role == 'user' else 'Assistant'}: {text}")
    out: List[str] = []
    used = 0
    for line in reversed(lines):
        if used + len(line) > TRANSCRIPT_CHARS and out:
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(reversed(out))


@dataclass(frozen=True)
class Exchange:
    """One user message and the replies after it, as the summarizer reads them."""

    at: float
    trivial: bool
    chars: int


def _turn_time(at: Any) -> float:
    """A transcript turn's time as epoch seconds (``created_at`` is a datetime)."""
    if isinstance(at, datetime):
        return at.timestamp()
    return float(at)


def _line_chars(msg: Any) -> int:
    """The characters ``transcript_text`` gives a message (0 for one it leaves out)."""
    role = getattr(msg, "role", None)
    content = getattr(msg, "content", None)
    if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
        return 0
    return min(len(" ".join(content.split())), MESSAGE_CHARS)


def exchanges(turns: Sequence[Tuple[Any, Any]]) -> List[Exchange]:
    """The conversation's exchanges in order: each user message with the assistant messages up to the next one."""
    from motet.core.conversations.trivial_message import is_trivial_message

    out: List[Exchange] = []
    for at, msg in turns:
        if getattr(msg, "role", None) == "user":
            out.append(Exchange(at=_turn_time(at), trivial=is_trivial_message(msg), chars=_line_chars(msg)))
        elif out and getattr(msg, "role", None) == "assistant":
            last = out[-1]
            out[-1] = Exchange(at=last.at, trivial=last.trivial, chars=last.chars + _line_chars(msg))
    return out


def _previous_summary(manager: Any, identity: Any, conversation_id: str) -> Optional[Tuple[float, List[str]]]:
    """The stored summary's ``summarized_at`` and sentences, or None when the conversation has none."""
    mem = manager._scoped_kv_store(identity)
    if mem is None:
        raise RuntimeError("Memory store not available for the conversation's summary")
    row = mem.get(summary_id(conversation_id))
    if row is None or row.type != SUMMARY_TYPE:
        return None
    meta = row.metadata or {}
    sentences = [str(s.get("text") or "") for s in meta.get("summary_sentences") or []
                 if isinstance(s, dict) and s.get("text")]
    return float(meta["summarized_at"]), sentences


def build_summary_messages(transcript: str, facts: Sequence[MemoryItem],
                           previous: Sequence[str] = ()) -> List[Message]:
    payload: Dict[str, Any] = {
        "facts": [{"ref": f"f{i}", "text": item.content} for i, item in enumerate(facts, start=1)],
        "transcript": transcript,
    }
    if previous:
        payload["previous_summary"] = list(previous)
    return [Message(role="system", content=SYSTEM_PROMPT),
            Message(role="user", content=json.dumps(payload, ensure_ascii=False, indent=1))]


def parse_summary(content: str, finish_reason: Optional[str], facts: Sequence[MemoryItem]) -> List[Dict[str, Any]]:
    """The summary's sentences with the ids of the facts each states. ValueError for a refusal or bad answer."""
    if str(finish_reason or "").lower() in ("refusal", "content_filter"):
        raise ValueError(f"the model refused ({finish_reason})")
    text = str(content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[4:] if text.lower().startswith("json") else text
    data = json.loads(text)
    raw = data.get("sentences") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise ValueError("no sentences list")
    refs = {f"f{i}": item.id for i, item in enumerate(facts, start=1)}
    out: List[Dict[str, Any]] = []
    for entry in raw[:MAX_SENTENCES]:
        if not isinstance(entry, dict):
            continue
        sentence = as_person_reads(str(entry.get("text") or "").strip())
        if not sentence:
            continue
        ids = [refs[r] for r in (entry.get("facts") or []) if isinstance(r, str) and r in refs]
        out.append({"text": sentence, "facts": ids})
    return out


def conversation_facts(manager: Any, identity: Any, conversation_id: str, limit: int = 30) -> List[MemoryItem]:
    """The person's facts (current or not) learned in ``conversation_id``, newest first."""
    rows = manager.list_facts(motet_context=identity, include_superseded=True, limit=500)
    return [r for r in rows if _evidence_conversation(r) == conversation_id][:limit]


def _evidence_conversation(item: MemoryItem) -> Optional[str]:
    """The conversation a fact was learned in (its evidence; the store writes it from the same id as the metadata)."""
    evidence = require_fact(item).evidence
    return evidence.conversation_id if evidence is not None else None


CallModel = Callable[[List[Message], OutputContract], Tuple[str, Optional[str], Optional[float]]]


def _log_summary_outcome(report: SummaryReport, conversation_id: str, identity: Any, model: Optional[str]) -> None:
    """The one line every summary run ends with, whatever its outcome."""
    logger.info("memory_summary_done", outcome=report.outcome, sentences=report.sentences,
                summary_id=report.summary_id, cost_usd=report.cost_usd, error_code=report.error_code or None,
                model=model, conversation_id=conversation_id, tenant_id=getattr(identity, "tenant_id", None))


def run_summary(manager: Any, identity: Any, conversation_id: str, turns: Sequence[Tuple[Any, Any]], *,
                call_model: CallModel, model: Optional[str] = None) -> SummaryReport:
    """Write or refresh one conversation's summary from its ``turns`` (``(created_at, Message)``, oldest first).

    A first summary needs ``FIRST_SUMMARY_EXCHANGES`` exchanges that are
    not trivial (``too_short``); a refresh needs ``REFRESH_NEW_CHARS`` in
    the exchanges after the stored summary (``too_little_new``), and reads
    the stored sentences and those turns only. Every return logs one
    ``memory_summary_done`` line with its ``outcome``. A model call that
    fails is ``model_failed`` (with ``error_code``, ``error``,
    ``retryable``) and logs ``memory_extraction_failed``
    (``work="summary"``). A refusal or bad answer writes nothing; a write
    failure raises.
    """
    from motet.core.models.adapters.provider_errors import model_call_failure

    report = SummaryReport(summary_id=summary_id(conversation_id))

    def done(outcome: str) -> SummaryReport:
        report.outcome = outcome
        _log_summary_outcome(report, conversation_id, identity, model)
        return report

    if not transcript_text([msg for _at, msg in turns]):
        return done("empty_conversation")
    substantive = [ex for ex in exchanges(turns) if not ex.trivial]
    previous = _previous_summary(manager, identity, conversation_id)
    if previous is None:
        if len(substantive) < FIRST_SUMMARY_EXCHANGES:
            return done("too_short")
        new_turns = list(turns)
        previous_sentences: List[str] = []
    else:
        covered_through, previous_sentences = previous
        if sum(ex.chars for ex in substantive if ex.at > covered_through) < REFRESH_NEW_CHARS:
            return done("too_little_new")
        new_turns = [(at, msg) for at, msg in turns if _turn_time(at) > covered_through]
    transcript = transcript_text([msg for _at, msg in new_turns])
    newest_turn = max(_turn_time(at) for at, _msg in turns)
    facts = conversation_facts(manager, identity, conversation_id)
    try:
        content, finish_reason, cost = call_model(
            build_summary_messages(transcript, facts, previous_sentences),
            OutputContract(format="json", json_schema=SUMMARY_SCHEMA, strict=True),
        )
    except Exception as exc:
        failure = model_call_failure(exc)
        report.outcome = "model_failed"
        report.error, report.error_code, report.retryable = failure.message, failure.code, failure.retryable
        logger.error("memory_extraction_failed", work="summary", stage="model", error_code=failure.code,
                     error=failure.message, retryable=failure.retryable, error_type=type(exc).__name__,
                     model=model, conversation_id=conversation_id, tenant_id=getattr(identity, "tenant_id", None))
        _log_summary_outcome(report, conversation_id, identity, model)
        return report
    report.cost_usd = cost
    try:
        sentences = parse_summary(content, finish_reason, facts)
    except (ValueError, TypeError) as exc:
        report.outcome = "refused" if "refused" in str(exc) else "malformed"
        report.error = str(exc)
        logger.warning("memory_summary_answer_unusable", outcome=report.outcome, error=str(exc),
                       conversation_id=conversation_id, tenant_id=getattr(identity, "tenant_id", None))
        _log_summary_outcome(report, conversation_id, identity, model)
        return report
    if not sentences:
        report.outcome = "nothing"
        _log_summary_outcome(report, conversation_id, identity, model)
        return report
    manager.store_memory(
        content=" ".join(s["text"] for s in sentences), type=SUMMARY_TYPE, item_id=report.summary_id,
        long_term=True, scope=MemoryScopeType.CONVERSATION, motet_context=identity,
        metadata={"conversation_id": conversation_id, "summary_sentences": sentences,
                  "summarized_at": newest_turn, "created_by": SUMMARIZER},
    )
    report.outcome = "stored"
    report.sentences = len(sentences)
    _log_summary_outcome(report, conversation_id, identity, model)
    return report


# ---------------------------------------------------------------------------
# Read: a conversation's summary for its owner
# ---------------------------------------------------------------------------

def read_summary(mem: Any, principal_id: str, conversation_id: str) -> Optional[Dict[str, Any]]:
    """``conversation_id``'s summary as its owner reads it, or None when it has none. One row, by id.

    ``text`` (the sentences joined), ``sentences`` (``text`` and the
    ``fact_ids`` it states) and ``summarized_at`` (ISO 8601, UTC). A row
    that does not decrypt raises (``RecordUnreadable``); another person's
    row is None.
    """
    row = mem.get(summary_id(conversation_id))
    if row is None or row.type != SUMMARY_TYPE or str(row.principal_id or "") != str(principal_id or ""):
        return None
    meta = row.metadata or {}
    if str(meta.get("conversation_id") or "") != str(conversation_id):
        return None
    sentences = [{"text": str(s.get("text") or ""), "fact_ids": [str(f) for f in (s.get("facts") or [])]}
                 for s in meta.get("summary_sentences") or [] if isinstance(s, dict) and s.get("text")]
    at = meta.get("summarized_at")
    summarized_at = (datetime.fromtimestamp(float(at), tz=timezone.utc).isoformat()
                     if isinstance(at, (int, float)) else None)
    return {"text": row.content, "sentences": sentences, "summarized_at": summarized_at}


# ---------------------------------------------------------------------------
# Forget: sentences that state a forgotten fact
# ---------------------------------------------------------------------------


def _stem(word: str) -> str:
    """A crude stem so "live", "lives" and "living" compare equal."""
    for suffix in ("ing", "ed", "es", "s", "e"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def _words(text: str) -> Set[str]:
    return {_stem(w) for w in _WORD.findall(str(text or "").lower()) if len(w) > 1 and w not in _STOP}


def states_fact(sentence: str, fact_text: str) -> bool:
    """True when ``sentence`` carries the fact's distinctive words (at least ``STATES_FACT_COVERAGE`` of them)."""
    fact_words = _words(fact_text)
    if len(fact_words) < 2:
        return bool(fact_words) and fact_words <= _words(sentence)
    return len(fact_words & _words(sentence)) / len(fact_words) >= STATES_FACT_COVERAGE


def clean_summary(sentences: Sequence[Dict[str, Any]], forgotten: Sequence[MemoryItem]) -> Tuple[List[Dict[str, Any]], int]:
    """The summary's sentences without those that name or state a forgotten fact; how many were removed."""
    ids = {f.id for f in forgotten}
    kept = [s for s in sentences
            if not (set(s.get("facts") or []) & ids) and not any(states_fact(s.get("text", ""), f.content)
                                                                 for f in forgotten)]
    return kept, len(sentences) - len(kept)


def forget_fact_summaries(manager: Any, mem: Any, identity: Any, forgotten: Sequence[MemoryItem]) -> int:
    """Remove the summary sentences that state ``forgotten`` facts; the number removed. Raises on a failed write.

    Only the summaries of the conversations the facts were learned in are
    read. A summary left empty is deleted with its vector; a changed one is
    rewritten in place (its owner kept) and indexed again.
    """
    facts = [f for f in forgotten if f.fact is not None]
    by_conversation: Dict[str, List[MemoryItem]] = {}
    for item in facts:
        conv = _evidence_conversation(item)
        if conv:
            by_conversation.setdefault(conv, []).append(item)
    removed = 0
    for conversation_id, items in by_conversation.items():
        row = mem.get(summary_id(conversation_id))
        if row is None or row.type != SUMMARY_TYPE:
            continue
        sentences = list((row.metadata or {}).get("summary_sentences") or [])
        kept, gone = clean_summary(sentences, items)
        if not gone:
            continue
        removed += gone
        if not kept:
            vec = getattr(manager._stack, "vector", None)
            if vec is not None:
                vec.delete_ids([row.id], tenant_id=identity.tenant_id, principal_id=None,
                               project_id=identity.project_id)
            mem.delete(row.id)
        else:
            row.metadata = {**(row.metadata or {}), "summary_sentences": kept}
            row.content = " ".join(s["text"] for s in kept)
            mem.upsert(row)
            if getattr(manager._stack, "vector", None) is not None:
                manager._dispatch_vector_index(row.id, identity)
        logger.info("memory_summary_sentences_forgotten", conversation_id=conversation_id, removed=gone,
                    deleted=not kept, tenant_id=identity.tenant_id)
    return removed


# ---------------------------------------------------------------------------
# The platform's fallback pass
# ---------------------------------------------------------------------------

TENANTS_PER_PASS = 8
PER_TENANT_PER_PASS = 4
PASS_CONCURRENCY = 2


def summarize_as_owner(tenant_id: str, due: DueSummary) -> Dict[str, Any]:
    """Run ``core.memory_summarize`` for one conversation as its owner; the command's data. Raises on failure."""
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.commands.distributed import DistributedCommand
    from motet.core.commands.response_models import parse_command_envelope
    from motet.core.workers import global_invoker

    DistributedCommand._ensure_commands_registered()
    registration = command_type_registry.get("core.memory_summarize")
    command = registration.implementation(
        task_id=str(uuid.uuid4()), conversation_id=due.conversation_id, tenant_id=tenant_id,
        principal_id=due.principal_id, project_id=due.project_id,
        data=registration.data_class.model_validate({"conversation_id": due.conversation_id,
                                                     "agent_id": due.agent_id or None}),
    )
    out = global_invoker.execute_command(command) or {}
    envelope = parse_command_envelope(out.get("result", out) if isinstance(out, dict) else out)
    if envelope.status != "success":
        raise RuntimeError(f"core.memory_summarize failed: "
                           f"{envelope.error.message if envelope.error else envelope.status}")
    return envelope.data if isinstance(envelope.data, dict) else {}


def summarize_overdue(redis: Any, tenants: Sequence[str], *, now: Optional[float] = None,
                      run: Optional[Callable[[str, DueSummary], Dict[str, Any]]] = None) -> Dict[str, Any]:
    """One platform pass: summaries ``FALLBACK_GRACE_SECONDS`` past due, a few per tenant, as each owner.

    A failed summary is logged and not retried (the conversation's next
    quiet spell schedules it again).
    """
    from motet.core.distributed.tenant_valkey_sleep import asleep_not_woken, is_asleep_error
    from motet.core.tenancy.tenant_status import tenant_disabled
    from motet.core.workers.concurrency_primitives import WorkerExecutor, WorkerLock

    runner = run or summarize_as_owner
    work: List[Tuple[str, DueSummary]] = []
    # A sleeping tenant's summaries wait for its wake (its next turn takes them): the pass does not wake it.
    asleep = asleep_not_woken()
    for tenant_id in tenants:
        if len({t for t, _ in work}) >= TENANTS_PER_PASS:
            break
        if tenant_id in asleep or tenant_disabled(tenant_id):
            continue
        try:
            due_now = take_due(redis, tenant_id, limit=PER_TENANT_PER_PASS, now=now, grace_seconds=FALLBACK_GRACE_SECONDS)
        except Exception as exc:
            if not is_asleep_error(exc):
                raise
            logger.info("memory_summary_tenant_asleep", tenant_id=tenant_id)  # it fell asleep since the set was read
            continue
        for due in due_now:
            work.append((tenant_id, due))
    report: Dict[str, Any] = {"summarized": 0, "skipped": 0, "failed": 0}
    counted = WorkerLock()

    def _one(tenant_id: str, due: DueSummary) -> None:
        try:
            outcome = (runner(tenant_id, due) or {}).get("outcome")
            key = "summarized" if outcome == "stored" else "skipped"
        except Exception as exc:
            logger.warning("memory_summary_pass_failed", tenant_id=tenant_id, conversation_id=due.conversation_id,
                           error=str(exc), error_type=type(exc).__name__)
            key = "failed"
        with counted:
            report[key] += 1

    with WorkerExecutor(max_workers=PASS_CONCURRENCY) as pool:
        for future in [pool.submit(_one, *item) for item in work]:
            future.result()
    if work:
        logger.info("memory_summary_pass", **report)
    return report


__all__ = [
    "DueSummary", "FALLBACK_GRACE_SECONDS", "MAX_SENTENCES", "PIGGYBACK_PER_TURN", "SUMMARIZER", "SUMMARY_SCHEMA",
    "SUMMARY_TYPE", "SummaryReport", "build_summary_messages", "clean_summary", "conversation_facts", "due_key",
    "forget_conversation", "forget_fact_summaries", "parse_summary", "read_summary", "run_summary", "schedule_summary",
    "states_fact", "summarize_as_owner", "summarize_overdue", "summary_id", "take_due", "transcript_text",
]
