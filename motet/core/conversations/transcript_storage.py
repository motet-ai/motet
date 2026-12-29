"""
Motet - Canonical Transcript Storage (impl-070)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    Persist one turn's canonical transcript to conversation-scoped memory.
    Used by finalize_turn, append_turn, and spawn_agents child first turns.
    Single place for: recall this agent's tool invocations, build transcript
    items, serialize, store. ``tool_summaries`` is always written (empty when
    this agent ran no tools) so conversation GET does not invent rail steps.
    ``thinking_ms`` (how long the agent thought) is stored beside
    ``thinking_text`` and only with it. ``model_calls`` is the turn's model
    calls as their activity rows read (``coerce_model_calls``), so a reload
    shows the steps the live rail did. Optional ``media`` is display-only
    artifact-backed image parts for chat
    reload (same list the live ``end`` event already carries), ``history_sent``
    (how much of the conversation the turn's model was sent, the ``end``
    event's record) is stored beside ``cost_usd``, and the
    turn's ``citations`` (file places and links) are built from its tool summaries and reply
    the way the ``end`` event's are and stored beside it. The display
    rows are the one place a failed tool summary (status ``error`` or
    ``failed``) gets its preview: the fixed ``tool_failed_message``, on write
    and on read, never the error text. A failed row keeps its ``code``
    (``tool_failed``, ``timeout`` ...), the same code the stream frame had.

    A row stores the turn's user message, tool items and assistant reply.
    A sub-agent's reply row stores the run's own messages (``ran``) in place
    of items rebuilt from the tool records.
    System messages are never stored: the agent prompt, skill catalog and
    memory context are rebuilt each turn.

    Turn ordering is deterministic via a per-conversation monotonic ``sequence``
    reserved at turn start and passed into finalize_turn. Storage writes a single
    completed ``conversation_transcript`` row for the turn. Optional
    ``conversation_id`` overrides ``motet.conversation_id`` so a spawn child
    turn can be written on its isolated conversation. Optional ``spawn_children``
    is display-only card-pointer metadata on the parent row when the caller
    passes it. While ``motet.replaying``, the writer re-issues ``memory.store_row``
    so a resumable journal hydrates and skips sequence allocation and the
    commit lock.

Dependencies:
    - motet.core.types: MemoryScopeType
    - motet.core.tools.citations: turn_citations (the row's citations)
    - motet.core.conversations.history_sent: coerce_history_sent (the row's history-sent record)
    - motet.core.tools.transcript_service: parse_and_dedupe_tool_invocation_memories
    - motet.core.conversations.transcript_codec: build_transcript_items_for_turn, serialize_transcript_items

Usage:
    from motet.core.conversations.transcript_storage import store_turn_transcript

    result = store_turn_transcript(motet, messages, assistant_response)
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from uuid import uuid4

import structlog
from pydantic import ValidationError

from motet.core.conversations.history_sent import coerce_history_sent
from motet.core.tools.citations import turn_citations
from motet.core.utils.redis_decode import decode_bytes

from ..types import (
    INBOX_METADATA_KEY,
    SENDER_AGENT,
    MemoryScopeType,
    Message,
    ToolCallRequest,
    is_inbox_message,
)

logger = structlog.get_logger(__name__)

# How long a command's claim on a sequence and a turn's commit stamp are kept (re-entry and replay windows).
_TRANSCRIPT_CLAIM_TTL_SECONDS = 30 * 24 * 3600  # 30 days


TOOL_SUMMARY_PREVIEW_MAX = 160
# How much of what a command printed a tool summary keeps (its end), so a reload shows it under its step.
TOOL_SUMMARY_OUTPUT_MAX = 16 << 10
_AGENT_TAG_PREFIX = "agent:"


def _display_thinking_text(value: Any) -> Optional[str]:
    """Non-empty reasoning string for row metadata, or None."""
    text = str(value or "").strip()
    return text or None


def coerce_thinking_ms(value: Any) -> Optional[int]:
    """How long an agent thought, in whole milliseconds, or None when not recorded."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return int(round(value))


def display_thinking_fields(thinking_text: Any, thinking_ms: Any = None) -> Dict[str, Any]:
    """``thinking_text`` and, only beside it, ``thinking_ms``; empty when there is no thinking."""
    text = _display_thinking_text(thinking_text)
    if not text:
        return {}
    fields: Dict[str, Any] = {"thinking_text": text}
    duration = coerce_thinking_ms(thinking_ms)
    if duration is not None:
        fields["thinking_ms"] = duration
    return fields


def coerce_model_calls(value: Any) -> List[Dict[str, Any]]:
    """A turn's model calls as their activity rows read (label, status, and when known step, duration_ms, model)."""
    if not isinstance(value, list):
        return []
    rows: List[Dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict) or not str(raw.get("label") or "").strip():
            continue
        row: Dict[str, Any] = {
            "label": str(raw["label"]).strip(),
            "status": "failed" if raw.get("status") == "failed" else "done",
        }
        for key in ("step", "duration_ms"):
            number = raw.get(key)
            if isinstance(number, (int, float)) and not isinstance(number, bool) and number >= 0:
                row[key] = int(number)
        model = str(raw.get("model") or "").strip()
        if model:
            row["model"] = model
        rows.append(row)
    return rows


def coerce_cost_usd(value: Any) -> Optional[float]:
    """Priced USD amount for display, or None when unknown (not free)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        amount = float(value)
        if amount > 0:
            return amount
    return None


def coerce_tool_summaries(value: Any) -> List[Dict[str, Any]]:
    """Sanitize display tool summaries. Empty input → []."""
    return list(_display_tool_summaries(value) or [])


def coerce_display_media(value: Any) -> List[Dict[str, Any]]:
    """Sanitize display MediaPart dicts. Empty input → []."""
    return list(_display_media(value) or [])


_SPAWN_PREVIEW_MAX = 160
_SPAWN_TITLE_MAX = 80


def conversation_title_from_text(text: str, *, max_len: int = _SPAWN_TITLE_MAX) -> str:
    """One-line conversation title from a spawn brief or first user message."""
    one_line = " ".join((text or "").split())
    if not one_line:
        return "New Chat"
    if len(one_line) > max_len:
        return one_line[:max_len].rstrip() + "…"
    return one_line


def coerce_spawn_children(value: Any) -> List[Dict[str, Any]]:
    """Sanitize parent-turn spawn card pointers. Empty input → []."""
    return list(_display_spawn_children(value) or [])


def overlay_spawn_child_pointer(
    existing: Dict[str, Any], incoming: Dict[str, Any]
) -> Dict[str, Any]:
    """Later filled fields win so a completed card replaces an early mint pointer."""
    merged = dict(existing)
    for key, value in incoming.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, list) and not value:
            continue
        merged[key] = value
    return merged


def _display_spawn_children(value: Any) -> Optional[List[Dict[str, Any]]]:
    """Card pointers for spawn children on a parent transcript row, or None."""
    if not isinstance(value, list) or not value:
        return None
    out: List[Dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict):
            continue
        child_cid = str(raw.get("child_conversation_id") or "").strip()
        agent_id = str(raw.get("agent_id") or "").strip()
        title = conversation_title_from_text(str(raw.get("title") or ""))
        if not child_cid:
            continue
        row: Dict[str, Any] = {
            "child_conversation_id": child_cid,
            "title": title,
        }
        if agent_id:
            row["agent_id"] = agent_id
        preview = raw.get("preview")
        if isinstance(preview, str) and preview.strip():
            row["preview"] = preview.strip()[:_SPAWN_PREVIEW_MAX]
        cost = coerce_cost_usd(raw.get("cost_usd"))
        if cost is not None:
            row["cost_usd"] = cost
        row.update(display_thinking_fields(raw.get("thinking_text"), raw.get("thinking_ms")))
        model_calls = coerce_model_calls(raw.get("model_calls"))
        if model_calls:
            row["model_calls"] = model_calls
        summaries = _display_tool_summaries(raw.get("tool_summaries"))
        if summaries:
            row["tool_summaries"] = summaries
        out.append(row)
    return out or None


def _display_media(value: Any) -> Optional[List[Dict[str, Any]]]:
    """Artifact-backed image parts for conversation reload, or None."""
    if not isinstance(value, list) or not value:
        return None
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, dict):
            continue
        artifact_id = str(raw.get("artifact_id") or "").strip()
        if not artifact_id or artifact_id in seen:
            continue
        seen.add(artifact_id)
        mime = str(raw.get("mime_type") or raw.get("mimeType") or "").strip() or "image/png"
        media_type = str(raw.get("media_type") or "image").strip() or "image"
        row: Dict[str, Any] = {
            "type": "media",
            "media_type": media_type,
            "mime_type": mime,
            "artifact_id": artifact_id,
        }
        alt = raw.get("alt")
        if isinstance(alt, str) and alt.strip():
            row["alt"] = alt.strip()
        out.append(row)
    return out or None


_CITATION_TEXT_FIELDS = ("citation_id", "kind", "artifact_id", "file", "title", "url", "record_id", "source", "section",
                         "snippet", "label", "tool_name", "api_path")


def _display_citations(value: Any) -> Optional[List[Dict[str, Any]]]:
    """The turn's file and link citations for conversation reload (``motet.core.tools.citations``), or None."""
    if not isinstance(value, list) or not value:
        return None
    out: List[Dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict):
            continue
        if raw.get("kind") == "link":
            if not str(raw.get("title") or "").strip() or not (raw.get("url") or raw.get("record_id")):
                continue
        elif raw.get("kind") != "file" or not str(raw.get("artifact_id") or "").strip():
            continue
        row: Dict[str, Any] = {key: str(raw[key]) for key in _CITATION_TEXT_FIELDS
                               if isinstance(raw.get(key), str) and raw[key].strip()}
        page = raw.get("page")
        if isinstance(page, int) and not isinstance(page, bool) and page > 0:
            row["page"] = page
        row["cited"] = raw.get("cited") is True
        if raw.get("project_file") is True:
            row["project_file"] = True
        out.append(row)
    return out or None


def coerce_display_citations(value: Any) -> List[Dict[str, Any]]:
    """Sanitize display citations (file and link). Empty input → []."""
    return list(_display_citations(value) or [])


def invocation_summaries(invocations: List[Any]) -> List[Dict[str, Any]]:
    """Display rows (name, status, preview) from finished tool invocation records, in the order they ran."""
    def started(inv: Any) -> Tuple[float, int]:
        at = getattr(inv, "started_at", None)
        return (at.timestamp() if at else 0.0, getattr(inv, "tool_call_index", None) or 0)

    rows: List[Dict[str, Any]] = []
    for inv in sorted(invocations or [], key=started):
        name = str(getattr(inv, "tool_name", "") or "").strip()
        status = getattr(getattr(inv, "status", None), "value", getattr(inv, "status", None))
        if not name or not status or status == "started":
            continue
        row: Dict[str, Any] = {"tool_name": name, "status": str(status)}
        preview = getattr(inv, "preview_observation", None)
        if isinstance(preview, str) and preview.strip():
            row["preview"] = preview
        rows.append(row)
    return rows


def _display_tool_summaries(value: Any) -> Optional[List[Dict[str, Any]]]:
    """Name/label/status/code/preview/output rows for conversation reload, or None.

    A failed row's preview is always the fixed failure message and its
    ``code`` the public error code of the recorded outcome: these rows reach
    clients, and the error text stays in the tool invocation record.
    """
    from motet.core.commands.public_errors import tool_failed_message
    from motet.core.tools.result_formatting import FAILED_TOOL_STATUSES

    if not isinstance(value, list) or not value:
        return None
    out: List[Dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("tool_name") or "").strip()
        if not name:
            continue
        status = str(raw.get("status") or "").strip()
        if not status:
            continue
        row: Dict[str, Any] = {"tool_name": name, "status": status}
        label = raw.get("label")
        if isinstance(label, str) and label.strip():
            row["label"] = label.strip()
        failed = status in FAILED_TOOL_STATUSES
        code = raw.get("code")
        if failed and isinstance(code, str) and code.strip():
            row["code"] = code.strip()
        preview = tool_failed_message(name) if failed else raw.get("preview")
        if isinstance(preview, str) and preview.strip():
            row["preview"] = preview.strip()[:TOOL_SUMMARY_PREVIEW_MAX]
        output = raw.get("output")
        if not failed and isinstance(output, str) and output:
            row["output"] = output[-TOOL_SUMMARY_OUTPUT_MAX:]
        step = _summary_step(raw.get("step"))
        if step is not None:
            row["step"] = step
        duration_ms = _summary_duration_ms(raw.get("duration_ms"))
        if duration_ms is not None:
            row["duration_ms"] = duration_ms
        offer = raw.get("conversation_offer")
        if not failed and isinstance(offer, dict) and offer.get("offer_id"):
            row["conversation_offer"] = {key: str(offer.get(key) or "")
                                         for key in ("offer_id", "title", "brief", "mode")}
        out.append(row)
    return out or None


def _summary_step(value: Any) -> Optional[int]:
    """Positive loop iteration for sidebar Step N, or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _summary_duration_ms(value: Any) -> Optional[int]:
    """Non-negative tool wall time in milliseconds, or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, float) and value >= 0:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None
_TRANSCRIPT_COMMIT_PREFIX = "conversation:"
_TRANSCRIPT_COMMIT_LOCK_SECONDS = 30


def _transcript_redis_key(logical_key: str, tenant_id: Optional[str]) -> str:
    from ..distributed.tenant_keys import tenant_or_platform_key

    return tenant_or_platform_key(tenant_id, logical_key)


def allocate_transcript_sequence(
    conversation_id: str,
    redis_client: Any,
    tenant_id: Optional[str] = None,
) -> int:
    """Reserve the next monotonic sequence number for a conversation transcript.

    Uses Redis INCR for atomicity. The counter never expires, as the
    conversation does not; after Valkey loses it, the platform's rebuild
    sets it to the highest sequence the change log holds.
    """
    seq_key = _transcript_redis_key(f"conversation:{conversation_id}:transcript_seq", tenant_id)
    return int(redis_client.incr(seq_key))


def allocate_transcript_sequence_once(
    conversation_id: str,
    redis_client: Any,
    *,
    owner_id: str,
    tenant_id: Optional[str] = None,
) -> int:
    """Allocate at most one sequence number per owner (replay-safe).

    A resumable turn body re-runs on every journal re-entry; a bare INCR there
    would allocate a fresh number per slice and could order the parent after
    sub-agents it spawned. The first allocation is cached under the owner id
    (the turn's command_id) and returned unchanged on every re-entry. Slices
    of one command never run concurrently, so read-then-set is race-free.
    """
    logical = f"conversation:{conversation_id}:transcript_seq_owner:{owner_id}"
    owner_key = _transcript_redis_key(logical, tenant_id)
    existing = redis_client.get(owner_key)
    if existing is not None:
        raw = decode_bytes(existing)
        return int(raw)
    seq = allocate_transcript_sequence(conversation_id, redis_client, tenant_id)
    redis_client.set(owner_key, str(seq), ex=_TRANSCRIPT_CLAIM_TTL_SECONDS)
    return seq


def _memory_item_agent_id(memory: Any) -> str:
    """Qualified agent id stamped on a tool_invocation memory, or empty."""
    meta = getattr(memory, "metadata", None) or {}
    if isinstance(meta, dict):
        raw = str(meta.get("agent_id") or "").strip()
        if raw:
            return raw
    for tag in getattr(memory, "tags", None) or []:
        text = str(tag or "").strip()
        if text.startswith(_AGENT_TAG_PREFIX) and text[len(_AGENT_TAG_PREFIX) :]:
            return text[len(_AGENT_TAG_PREFIX) :]
    return ""


def _tool_invocations_for_agent(memories: Any, agent_id: Optional[str]) -> List[Any]:
    """Keep invocations that belong to this transcript's authoring agent.

    In-thread children share the parent conversation and task. Without this
    filter, a no-tool panelist row would ingest the parent's tool_invocation
    memories. When ``agent_id`` is missing, keep the unfiltered list.
    """
    rows = list(memories or [])
    author = str(agent_id or "").strip()
    if not author:
        return rows
    return [row for row in rows if _memory_item_agent_id(row) == author]


def _is_sub_agents_own_conversation(motet: Any, conversation_id: Optional[str], agent_id: Optional[str]) -> bool:
    from ..agents import CORE_SUBAGENT_ID
    from .lineage import is_child_conversation_id

    return agent_id == CORE_SUBAGENT_ID and is_child_conversation_id(
        conversation_id, tenant_id=getattr(motet, "tenant_id", None))


def _stored_calls(motet: Any, conversation_id: Optional[str],
                  task_ids: Optional[Sequence[str]] = None) -> List[ToolCallRequest]:
    """The tool calls the conversation's stored turns hold, oldest first; with ``task_ids``, those tasks' alone."""
    from .transcript_codec import deserialize_transcript_items

    rows = motet.memory.recall_conversation(
        conversation_id=conversation_id, types=["conversation_transcript"], limit=500)
    held = [getattr(row, "metadata", None) or {} for row in rows or []]
    if task_ids is not None:
        held = [metadata for metadata in held if metadata.get("task_id") in task_ids]
    calls: List[ToolCallRequest] = []
    for metadata in sorted(held, key=lambda metadata: int(metadata.get("sequence") or 0)):
        for item in deserialize_transcript_items(metadata.get("items")):
            if isinstance(item, ToolCallRequest):
                calls.append(item)
            elif isinstance(item, Message):
                calls.extend(item.tool_calls_canonical or [])
    return calls


def _stored_call_ids(motet: Any, conversation_id: Optional[str]) -> Set[str]:
    """The ids of the tool calls the conversation's stored turns hold."""
    return {call.call_id for call in _stored_calls(motet, conversation_id)}


def not_stored_yet(motet: Any, conversation_id: Optional[str], ran: List[Message]) -> List[Message]:
    """``ran`` without the calls, and their results, that a row of an earlier slice already holds.

    A slice before a suspension may have stored a row (a sign-in stop does), and the resumed run holds those
    messages again, at its start. So only leading calls that repeat the last ones stored are left out: the same
    call made again later is a call of its own. When the rows cannot be read, all of ``ran`` is kept: a call
    stored twice is better than one lost.
    """
    from ..tools.tool_transcripts import earlier_task_ids

    def key(call: ToolCallRequest) -> Tuple[str, str, str]:
        return (call.call_id, call.tool_name, call.arguments_json or "")

    earlier = earlier_task_ids(motet)
    if not earlier:
        return ran
    try:
        stored = [key(call) for call in _stored_calls(motet, conversation_id, earlier)]
    except Exception as exc:
        logger.warning("earlier_slice_calls_not_read", conversation_id=conversation_id, error=str(exc),
                       error_type=type(exc).__name__, exc_info=True)
        return ran
    own = [key(call) for message in ran for call in message.tool_calls_canonical or []]
    held = next((n for n in range(min(len(stored), len(own)), 0, -1) if stored[-n:] == own[:n]), 0)
    left_out: Set[Optional[str]] = set()
    kept: List[Message] = []
    for message in ran:
        if message.tool_calls_canonical:
            repeated, calls = message.tool_calls_canonical[:held], message.tool_calls_canonical[held:]
            left_out = {call.call_id for call in repeated}
            held -= len(repeated)
            if calls:
                kept.append(message.model_copy(update={"tool_calls_canonical": calls}))
        elif message.role != "tool" or message.tool_call_id not in left_out:
            kept.append(message)
    return kept


def resolve_transcript_agent_id(
    motet: Any,
    *,
    explicit: Optional[str] = None,
) -> Optional[str]:
    """
    Qualified registry id for the agent that produced this transcript turn (ADR-0083).

    Uses explicit value when provided; otherwise ``motet.metadata`` keys
    ``agent_id`` / ``configured_agent_id`` / ``configured_agent_qualified_id``.
    """
    from ..agents import resolve_agent_id

    raw = (explicit or "").strip() if explicit else ""
    if not raw and motet:
        meta = getattr(motet, "metadata", None)
        if isinstance(meta, dict):
            for key in ("agent_id", "configured_agent_id", "configured_agent_qualified_id"):
                v = meta.get(key)
                if v and str(v).strip():
                    raw = str(v).strip()
                    break
    if not raw:
        return None
    try:
        return resolve_agent_id(raw)
    except Exception:
        return raw


def _left_unanswered(message: Message) -> bool:
    """A message an earlier turn was sent and never answered, that no row holds (a replayed one names its row)."""
    from .transcript_replay import TURN_SEQUENCE_KEY

    return (message.role == "user" and is_inbox_message(message)
            and TURN_SEQUENCE_KEY not in (message.metadata or {}))


def _starts_turn(message: Message) -> bool:
    """The request of this turn: the person's message, or another conversation's ask that no row holds yet."""
    from .transcript_replay import TURN_SEQUENCE_KEY

    if message.role != "user":
        return False
    if not is_inbox_message(message):
        return True
    metadata = message.metadata or {}
    return metadata[INBOX_METADATA_KEY].get("sender") == SENDER_AGENT and TURN_SEQUENCE_KEY not in metadata


def turn_delta(messages: List[Message]) -> Tuple[List[Message], List[Message]]:
    """What a turn adds to its conversation, from the messages it ran on: ``(before its work, during it)``.

    Before: the message that started it, after any an earlier turn was sent
    and never answered. During: the messages that joined it while it ran and
    the replies it had finished by then. Their files are named, not copied:
    a later turn reads them again.
    """
    at = next((i for i in range(len(messages) - 1, -1, -1) if _starts_turn(messages[i])), None)
    if at is None:
        return [], [m.model_copy(update={"content_parts": None}) for m in messages if is_inbox_message(m)]
    first = at
    while first > 0 and _left_unanswered(messages[first - 1]):
        first -= 1
    left = [m.model_copy(update={"content_parts": None}) for m in messages[first:at]]
    during = [m.model_copy(update={"content_parts": None}) for m in messages[at + 1:] if is_inbox_message(m)]
    return [*left, messages[at]], during


def store_turn_transcript(
    motet: Any,
    messages: List[Any],
    assistant_response: str,
    *,
    agent_id: Optional[str] = None,
    root_turn: Optional[bool] = None,
    root_agent_id: Optional[str] = None,
    parent_agent_id: Optional[str] = None,
    transcript_sequence: Optional[int] = None,
    pending_action_carry: Optional[Dict[str, Any]] = None,
    assistant_metadata: Optional[Dict[str, Any]] = None,
    include_tool_invocations: bool = True,
    thinking_text: Optional[str] = None,
    thinking_ms: Optional[int] = None,
    model_calls: Optional[List[Dict[str, Any]]] = None,
    tool_summaries: Optional[List[Dict[str, Any]]] = None,
    media: Optional[List[Dict[str, Any]]] = None,
    cost_usd: Optional[float] = None,
    conversation_id: Optional[str] = None,
    spawn_children: Optional[List[Dict[str, Any]]] = None,
    history_sent: Optional[Dict[str, Any]] = None,
    summaries_from_invocations: bool = False,
    joined: Optional[List[Message]] = None,
    ran: Optional[List[Message]] = None,
) -> Dict[str, Any]:
    """
    Persist this turn as one conversation_transcript memory (impl-070).

    Recalls tool invocations for this task, builds canonical TranscriptItems,
    serializes, and stores. Caller must ensure motet.memory has store
    and recall_conversation. ``conversation_id`` overrides ``motet.conversation_id``
    when writing an isolated spawn-child turn. ``spawn_children`` is stored
    as display-only card pointers when the caller passes them. ``media`` is
    stored as display-only artifact-backed image parts for chat reload. The
    turn's citations are built from ``tool_summaries`` and the reply
    (``turn_citations``) and stored the same way.

    ADR-0121 Phase 1 writer: when the assistant response ends with a question
    (tail-question heuristic), a heuristic ``pending_action`` marker carrying
    the question text and this turn's tool shortlist is attached to the root
    assistant Message. Otherwise, when the caller passes
    ``pending_action_carry`` (an unconsumed deferred proposal, already
    incremented and cap-checked by the reader), that marker is re-attached so
    a deferral does not silently bury the pending proposal. Only root turns
    write markers. ``assistant_metadata`` (state the next turn reads, such as
    the active skill ids) is stored on the same assistant Message.
    ``summaries_from_invocations`` builds the display ``tool_summaries``
    from the turn's recorded tool calls when the caller has none (a turn
    the person stopped has no loop result to read them from); a call that
    only started is not among them. ``joined`` are the messages that joined a
    turn whose first message has its own row already (a sub-agent's brief);
    otherwise they are found in ``messages``. ``ran`` are a loop's own replies
    that called tools and their results, stored in place of the tool records;
    the caller leaves out what an earlier row holds (``not_stored_yet``).

    Returns:
        Dict with canonical_transcript_stored, conversation_stored, items_stored (1),
        or canonical_transcript_error on inner failure.
    """
    result: Dict[str, Any] = {
        "canonical_transcript_stored": False,
        "conversation_stored": False,
        "items_stored": 0,
    }
    if not getattr(motet, "memory", None) or not hasattr(motet.memory, "store_row"):
        return result
    if not hasattr(motet.memory, "recall_conversation"):
        return result

    try:
        from ..tools.tool_transcripts import earlier_task_ids
        from ..tools.transcript_service import parse_and_dedupe_tool_invocation_memories
        from .transcript_codec import build_transcript_items_for_turn, serialize_transcript_items

        cid = str(conversation_id or getattr(motet, "conversation_id", None) or "").strip() or None
        if getattr(motet, "replaying", False):
            # First slice already reserved the sequence and wrote the row.
            # Re-issue memory.store_row so a resumable journal hydrates; skip
            # INCR / commit / lock (those would diverge or skip the do()).
            motet.memory.store_row(
                content="Canonical transcript for replay.",
                type="conversation_transcript",
                metadata={
                    "schema_version": "1.0",
                    "conversation_id": cid,
                    "task_id": motet.task_id,
                },
                scope=MemoryScopeType.CONVERSATION,
            )
            result["canonical_transcript_stored"] = True
            result["conversation_stored"] = True
            result["duplicate_replay"] = True
            return result
        resolved_author = resolve_transcript_agent_id(motet, explicit=agent_id)
        invs: List[Any] = []
        if include_tool_invocations:
            # A sub-agent's own conversation holds only its calls, and each is recorded under the id of its run
            # (the parent's, with a spawn number), not under core.subagent, the agent its turns are stored as.
            sub_agents_own = _is_sub_agents_own_conversation(motet, cid, resolved_author)
            tool_memories = motet.memory.recall_conversation(
                conversation_id=cid,
                types=["tool_invocation"],
                limit=500,
            )
            if not sub_agents_own:
                tool_memories = _tool_invocations_for_agent(tool_memories, resolved_author)
            earlier = earlier_task_ids(motet)
            invs = parse_and_dedupe_tool_invocation_memories(
                tool_memories,
                task_id=motet.task_id,
                earlier_task_ids=earlier,
                log_started_only=True,
                log_context={
                    "conversation_id": cid,
                    "task_id": motet.task_id,
                    "agent_id": resolved_author,
                },
            )
            if (sub_agents_own or earlier) and invs:
                # An agent can ask its sub-agent again within one turn, and a slice before a suspension may have
                # stored a row (a sign-in stop does): the records then include calls a row already holds.
                stored = _stored_call_ids(motet, cid)
                invs = [inv for inv in invs if inv.tool_call_id not in stored]

        # Persist the turn delta: the message that started the turn and the
        # messages that joined it while it ran. System
        # messages (agent prompt, skill catalog, memory context) are rebuilt
        # every turn and never stored, so history never carries them to a
        # client and replay never prepends a stale prompt.
        normalized_messages: List[Message] = []
        for raw_msg in messages or []:
            if isinstance(raw_msg, Message):
                normalized_messages.append(raw_msg)
                continue
            if isinstance(raw_msg, dict):
                try:
                    normalized_messages.append(Message.model_validate(raw_msg))
                except ValidationError as e:
                    logger.warning("store_turn_transcript_message_invalid", conversation_id=cid, error=str(e))

        turn_messages, during = turn_delta(normalized_messages)
        if root_turn is not None and not root_turn:
            turn_messages, during = [], []
        if joined:
            during = turn_delta(joined)[1]

        # ADR-0121 Phase 1 writer: heuristic marker when this turn asks a
        # tail question; otherwise re-attach an unconsumed deferred proposal
        # passed by the reader. A fresh proposal always wins over carry.
        pending_marker: Optional[Dict[str, Any]] = None
        if root_turn is not False:
            from .pending_action import build_heuristic_marker

            tool_shortlist = [inv.tool_name for inv in invs if getattr(inv, "tool_name", None)]
            pending_marker = build_heuristic_marker(assistant_response, tool_shortlist)
            if pending_marker is not None:
                logger.info(
                    "pending_action_written",
                    conversation_id=cid,
                    task_id=motet.task_id,
                    marker_id=pending_marker.get("marker_id"),
                    source=pending_marker.get("source"),
                    tool_shortlist_size=len(pending_marker.get("tool_shortlist") or []),
                )
            elif isinstance(pending_action_carry, dict) and pending_action_carry:
                pending_marker = dict(pending_action_carry)
                logger.info(
                    "pending_action_carried_forward",
                    conversation_id=cid,
                    task_id=motet.task_id,
                    marker_id=pending_marker.get("marker_id"),
                    carried_forward=pending_marker.get("carried_forward"),
                )

        items = build_transcript_items_for_turn(
            turn_messages,
            invs,
            assistant_response,
            agent_id=resolved_author,
            pending_action=pending_marker,
            assistant_metadata=assistant_metadata,
            joined=during,
            ran=ran,
        )
        transcript_payload = serialize_transcript_items(items)
        display_thinking = display_thinking_fields(thinking_text, thinking_ms)
        display_model_calls = coerce_model_calls(model_calls)
        if summaries_from_invocations and not tool_summaries:
            tool_summaries = invocation_summaries(invs)
        display_summaries = _display_tool_summaries(tool_summaries) or []
        display_media = _display_media(media)
        display_citations = _display_citations(turn_citations(tool_summaries, assistant_response))
        display_cost = coerce_cost_usd(cost_usd)
        display_history_sent = coerce_history_sent(history_sent)
        display_spawn_children = _display_spawn_children(spawn_children)

        if transcript_sequence is not None:
            seq = int(transcript_sequence)
        else:
            assert motet.redis is not None, "Redis is required for transcript sequence allocation"
            seq = allocate_transcript_sequence(
                cid,
                motet.redis,
                tenant_id=getattr(motet, "tenant_id", None),
            )

        redis_client = getattr(motet, "redis", None)
        commit_logical = f"{_TRANSCRIPT_COMMIT_PREFIX}{cid}:transcript_commit:{seq}"
        commit_key = _transcript_redis_key(commit_logical, getattr(motet, "tenant_id", None))
        lock_key = f"{commit_key}:lock"
        hash_body: Dict[str, Any] = {
            "items": transcript_payload,
            "tool_summaries": display_summaries,
        }
        hash_body.update(display_thinking)
        if display_model_calls:
            hash_body["model_calls"] = display_model_calls
        if display_media:
            hash_body["media"] = display_media
        if display_citations:
            hash_body["citations"] = display_citations
        if display_cost is not None:
            hash_body["cost_usd"] = display_cost
        if display_history_sent is not None:
            hash_body["history_sent"] = display_history_sent
        if display_spawn_children:
            hash_body["spawn_children"] = display_spawn_children
        payload_hash = hashlib.sha256(
            json.dumps(hash_body, sort_keys=True, ensure_ascii=True).encode("utf-8")
        ).hexdigest()

        if redis_client is not None and cid:
            existing_raw = redis_client.get(commit_key)
            if existing_raw:
                existing_text = (
                    existing_raw.decode("utf-8", errors="replace")
                    if isinstance(existing_raw, (bytes, bytearray))
                    else str(existing_raw)
                )
                if existing_text == payload_hash:
                    logger.info(
                        "transcript_sequence_duplicate_replay",
                        conversation_id=cid,
                        sequence=seq,
                        task_id=motet.task_id,
                    )
                    result["canonical_transcript_stored"] = True
                    result["conversation_stored"] = True
                    result["sequence"] = seq
                    result["duplicate_replay"] = True
                    return result
                logger.warning(
                    "transcript_sequence_conflict",
                    conversation_id=cid,
                    sequence=seq,
                    task_id=motet.task_id,
                    existing_hash=existing_text,
                    incoming_hash=payload_hash,
                )
                result["canonical_transcript_error"] = f"transcript sequence conflict at {seq}"
                result["sequence"] = seq
                result["sequence_conflict"] = True
                return result

            lock_token = str(uuid4())
            lock_acquired = bool(
                redis_client.set(lock_key, lock_token, nx=True, ex=_TRANSCRIPT_COMMIT_LOCK_SECONDS)
            )
            if not lock_acquired:
                logger.warning(
                    "transcript_sequence_lock_contention",
                    conversation_id=cid,
                    sequence=seq,
                    task_id=motet.task_id,
                )
                result["canonical_transcript_error"] = f"transcript sequence lock contention at {seq}"
                result["sequence"] = seq
                result["sequence_conflict"] = True
                return result

        meta_body: Dict[str, Any] = {
            "schema_version": "1.0",
            "task_id": motet.task_id,
            "conversation_id": cid,
            "timestamp": time.time(),
            "sequence": seq,
            "status": "completed",
            "items": transcript_payload,
        }
        # Issue #139: attribute the writing principal for audit (ownership is
        # enforced separately in conversations.ownership).
        principal_id = str(getattr(motet, "principal_id", "") or "").strip()
        if principal_id:
            meta_body["principal_id"] = principal_id
        if root_turn is not None:
            meta_body["root_turn"] = bool(root_turn)
        if root_agent_id:
            meta_body["root_agent_id"] = str(root_agent_id).strip()
        if parent_agent_id:
            meta_body["parent_agent_id"] = str(parent_agent_id).strip()
        if resolved_author:
            meta_body["agent_id"] = resolved_author
        meta_body.update(display_thinking)
        if display_model_calls:
            meta_body["model_calls"] = display_model_calls
        meta_body["tool_summaries"] = display_summaries
        if display_media:
            meta_body["media"] = display_media
        if display_citations:
            meta_body["citations"] = display_citations
        if display_cost is not None:
            meta_body["cost_usd"] = display_cost
        if display_history_sent is not None:
            meta_body["history_sent"] = display_history_sent
        if display_spawn_children:
            meta_body["spawn_children"] = display_spawn_children
        try:
            motet.memory.store_row(
                content="Canonical transcript for replay.",
                type="conversation_transcript",
                metadata=meta_body,
                scope=MemoryScopeType.CONVERSATION,
            )
            result["canonical_transcript_stored"] = True
            result["conversation_stored"] = True
            result["items_stored"] = 1
            result["sequence"] = seq
            if redis_client is not None and cid:
                redis_client.set(commit_key, payload_hash, ex=_TRANSCRIPT_CLAIM_TTL_SECONDS)
        finally:
            if redis_client is not None and cid:
                try:
                    redis_client.delete(lock_key)
                except Exception as unlock_err:
                    # The lock expires on its own; a missed delete only delays the next writer.
                    logger.warning("store_turn_transcript_unlock_failed", conversation_id=cid,
                                   error=str(unlock_err), error_type=type(unlock_err).__name__)
    except Exception as e:
        # The reply already reached the user; its transcript row did not land. The turn must still
        # finish, so this is not re-raised, but it is an error (the conversation is now missing a
        # turn) and finalize_turn copies it onto the command's envelope as a warning.
        logger.error(
            "store_turn_transcript_failed",
            conversation_id=cid if "cid" in locals() else getattr(motet, "conversation_id", None),
            task_id=getattr(motet, "task_id", None),
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        result["canonical_transcript_error"] = str(e)
    return result


__all__ = [
    "allocate_transcript_sequence",
    "coerce_cost_usd",
    "coerce_spawn_children",
    "overlay_spawn_child_pointer",
    "coerce_display_citations",
    "coerce_display_media",
    "coerce_tool_summaries",
    "invocation_summaries",
    "conversation_title_from_text",
    "store_turn_transcript",
    "resolve_transcript_agent_id",
]
