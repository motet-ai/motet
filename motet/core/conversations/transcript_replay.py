"""
Motet - Canonical Transcript Replay (impl-070)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    Helpers for replaying canonical conversation_transcript memories into
    Message lists: get_conversation_history_from_transcripts (used by prepare_context
    and conversation_get), get_conversation_turns_between (a range of turns by
    sequence, for the earlier-turns summary), get_conversation_page (a page of
    turns below a cursor, newest page first, for conversation_get), all rendered by
    render_transcript_rows, merge_conversation_history (the stored history and the request's new turn, for prepare_context),
    and message_to_history_item (API history item shape for conversation_get).
    Display-only ``thinking_text``, ``thinking_ms``, ``model_calls``, ``tool_summaries``, ``media``,
    ``citations``, ``cost_usd``, ``history_sent`` and ``spawn_children`` on a transcript row
    (``DISPLAY_METADATA_KEYS``) are copied onto the last assistant message
    metadata for GET. Rail steps come from that row's stored
    ``tool_summaries`` (empty means this agent ran no tools). ``media`` is the
    same artifact-backed list the live end event already carries.
    prepare_context strips these (``without_display_metadata``) so the next model turn does not see them as
    content or extra tool messages. Parent conversation GET skips ``core.subagent`` transcript
    rows (spawn-child briefs/replies). Isolated-child GET keeps those rows.
    Parentage comes from the lineage index, not the conversation id string.
    A reply's row also holds what the agent wrote before its tool calls
    (``text_before_tools``); conversation GET shows it above the reply and
    replay never sends it to the model.

    message_to_history_item returns only user and assistant messages: system
    prompts and skill text, and tool results (raw tool output, error text,
    internal meta), never reach a client. Nor do the steps of a sub-agent's
    run that its reply's row keeps (``RUN_STEP_KEY``). A turn's tools show as
    the assistant item's ``tool_summaries``. The model's context is rendered
    from the same transcript rows by prepare_context, not from these items,
    so it keeps the tool messages. A call of a sub-agent's run that an
    earlier row holds with the same result is rendered once.

    load_root_turn_tail reads, once per turn, the metadata the newest root
    turn stored on its assistant message (the pending-action marker, the
    active skill ids).

    Before rendering, offloaded tool-call arguments are hydrated from
    ArtifactStore so provider replay receives unmodified valid JSON.

    Read failures: a store error (an arguments artifact that does not open,
    Valkey or S3 unreachable) raises and fails the read, which can be retried.
    One stored turn that does not decode is logged at warning
    (``transcript_replay_turn_unreadable``, with its memory id) and replayed
    as a short assistant placeholder (``UNREADABLE_TURN_TEXT``, metadata
    ``unreadable_turn``), so one bad row neither vanishes silently nor makes
    the conversation unusable.

    Ordering: transcripts are sorted by metadata.sequence (atomic per-conversation
    counter from transcript_storage); Redis is required so sequences are always
    available. A row without a valid sequence is skipped and logged. Each
    rendered message carries its turn's sequence in ``TURN_SEQUENCE_KEY``,
    from which prepare_context counts the turns left out. User messages
    are deduplicated only when identical duplicates are adjacent, so parallel
    agent turns don't produce repeated bubbles while preserving legitimate
    same-content user turns across time.
    Ordering is resolved on the backend in one pass: within each user turn,
    non-root assistants are emitted before root assistants so replay matches the
    streamed panel flow (sub-agents first, final synthesis last). Assistant
    messages that carry tool_calls keep their immediately following tool-result
    messages glued during that reorder so providers never see orphan role=tool
    turns (Chat Completions / DeepSeek / Moonshot).

    Merge: with stored turns, prepare_context's history is the stored
    history, then the request's system messages and its new turn (from
    after the last assistant message before its last user message, so a
    trailing assistant prefill stays). A client's copy of earlier turns is dropped by
    position, never matched by text, so a repeated message keeps its earlier
    copy and the history's start, and the provider's cached prefix, stay put.

Dependencies:
    -.transcript_codec: deserialize_transcript_items
    -.transcript_rendering: render_transcript_items_to_messages
    - motet.memory: recall_conversation

Usage:
    from motet.core.conversations.transcript_replay import get_conversation_history_from_transcripts

    # Prepare context: messages only
    conversation_history = [msg for _, msg in get_conversation_history_from_transcripts(motet, conversation_id)]

    # API: messages with created_at for response
    for created_at, msg in get_conversation_history_from_transcripts(motet, conversation_id):
        hist.append({"content": msg.content, "role": msg.role, "created_at": format_ts(created_at)})
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
import structlog
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, MutableMapping, NamedTuple, Optional, Sequence, Tuple

from motet.core.conversations.started import BRIEF_METADATA_KEY, without_note
from motet.core.types import (
    INBOX_METADATA_KEY,
    RUN_STEP_KEY,
    SENDER_AGENT,
    SENDER_PARENT,
    SENDER_RUNTIME,
    is_inbox_message,
)

logger = structlog.get_logger(__name__)

if TYPE_CHECKING:
    from ..types import Message
else:
    Message = Any

# The roles conversation GET returns to a client.
HISTORY_ROLES = frozenset({"user", "assistant"})


# A stored turn that cannot be decoded (a bad item, a field of the wrong
# type). Store and decrypt errors (RecordUnreadable, connection errors) are
# not in this tuple: they raise.
_TURN_DECODE_ERRORS = (TypeError, ValueError, KeyError, AttributeError)

UNREADABLE_TURN_TEXT = "[One earlier turn could not be read.]"


def _unreadable_turn(created_at: Any, memory_id: Any, error: BaseException) -> Tuple[Any, "Message", bool]:
    """Log one stored turn that does not decode and return the short placeholder replayed in its place."""
    from ..types import Message as _Message

    logger.warning(
        "transcript_replay_turn_unreadable",
        memory_id=memory_id,
        error=str(error),
        error_type=type(error).__name__,
    )
    placeholder = _Message(role="assistant", content=UNREADABLE_TURN_TEXT, metadata={"unreadable_turn": True})
    return (created_at, placeholder, False)


def _display_thinking_text(msg: Any) -> str:
    """thinking_text stored on message metadata for conversation GET."""
    meta = getattr(msg, "metadata", None) or {}
    if not isinstance(meta, dict):
        return ""
    raw = meta.get("thinking_text")
    return raw.strip() if isinstance(raw, str) else ""


def _stamp_thinking_on_assistant(msgs: List[Any], thinking_text: str, thinking_ms: Any = None) -> None:
    """Attach display thinking (and how long it took) to the last assistant message of one transcript row."""
    from motet.core.conversations.transcript_storage import display_thinking_fields

    fields = display_thinking_fields(thinking_text, thinking_ms)
    if not fields:
        return
    for msg in reversed(msgs):
        if getattr(msg, "role", None) != "assistant":
            continue
        msg.metadata = {**(getattr(msg, "metadata", None) or {}), **fields}
        return


def _coerce_row_tool_summaries(value: Any) -> List[Dict[str, Any]]:
    """Stored summaries, or empty when the row has none."""
    from motet.core.conversations.transcript_storage import coerce_tool_summaries

    return coerce_tool_summaries(value)


def _stamp_tool_summaries_on_assistant(msgs: List[Any], summaries: List[Dict[str, Any]]) -> None:
    """Attach display tool summaries to the last assistant of one transcript row."""
    if not summaries:
        return
    for msg in reversed(msgs):
        if getattr(msg, "role", None) != "assistant":
            continue
        meta = dict(getattr(msg, "metadata", None) or {})
        meta["tool_summaries"] = summaries
        msg.metadata = meta
        return


#: The metadata key on each history message holding its turn's ``metadata.sequence`` (the turn's number in its
#: conversation); ``core.prepare_context`` counts the turns left out from it.
TURN_SEQUENCE_KEY = "turn_sequence"

#: Conversation-reload fields a transcript row puts on its assistant message's metadata.
#: They are for clients; prepare_context strips them before the model sees the history.
DISPLAY_METADATA_KEYS = (
    "thinking_text", "thinking_ms", "model_calls", "tool_summaries", "media", "citations", "cost_usd",
    "history_sent", "spawn_children",
)


def without_display_metadata(metadata: Any) -> Dict[str, Any]:
    """A copy of message metadata without the conversation-reload fields."""
    if not isinstance(metadata, dict):
        return {}
    return {key: value for key, value in metadata.items() if key not in DISPLAY_METADATA_KEYS}


def _stamp_list_on_assistant(msgs: List[Any], key: str, values: List[Dict[str, Any]]) -> None:
    """Attach a display list (model calls, media, citations) to the last assistant of one transcript row."""
    if not values:
        return
    for msg in reversed(msgs):
        if getattr(msg, "role", None) != "assistant":
            continue
        meta = dict(getattr(msg, "metadata", None) or {})
        meta[key] = values
        msg.metadata = meta
        return


def _stamp_cost_on_assistant(msgs: List[Any], cost_usd: Optional[float]) -> None:
    """Attach priced loop cost to the last assistant of one transcript row."""
    from motet.core.conversations.transcript_storage import coerce_cost_usd

    amount = coerce_cost_usd(cost_usd)
    if amount is None:
        return
    for msg in reversed(msgs):
        if getattr(msg, "role", None) != "assistant":
            continue
        meta = dict(getattr(msg, "metadata", None) or {})
        meta["cost_usd"] = amount
        msg.metadata = meta
        return


def _stamp_history_sent_on_assistant(msgs: List[Any], history_sent: Any) -> None:
    """Attach the turn's history-sent record to the last assistant of one transcript row."""
    from motet.core.conversations.history_sent import coerce_history_sent

    record = coerce_history_sent(history_sent)
    if record is None:
        return
    for msg in reversed(msgs):
        if getattr(msg, "role", None) != "assistant":
            continue
        meta = dict(getattr(msg, "metadata", None) or {})
        meta["history_sent"] = record
        msg.metadata = meta
        return


def _stamp_spawn_children_on_assistant(msgs: List[Any], spawn_children: List[Dict[str, Any]]) -> None:
    """Attach spawn card pointers to the last assistant of one transcript row."""
    if not spawn_children:
        return
    for msg in reversed(msgs):
        if getattr(msg, "role", None) != "assistant":
            continue
        meta = dict(getattr(msg, "metadata", None) or {})
        meta["spawn_children"] = spawn_children
        msg.metadata = meta
        return


def _message_has_tool_calls(msg: Any) -> bool:
    """True when an assistant message declares one or more tool_calls."""
    from motet.core.models.adapters.tool_call_codec import message_has_tool_calls

    return message_has_tool_calls(msg)


def _order_turn_messages(out: List[Tuple[Any, "Message", bool]]) -> List[Tuple[Any, "Message", bool]]:
    """Within each user turn, place root assistant entries after sub-agent entries.

    Backend canonical ordering contract for replay:
    ``user -> sub-agents -> root assistant``.
    A root assistant is identified by ``root_turn``/``root_agent_id`` metadata
    resolved in ``get_conversation_history_from_transcripts``.

    Assistant messages that carry ``tool_calls`` keep any immediately following
    ``role=tool`` messages attached while reordering. Sequence reservation can
    place a root synthesis transcript before later sub-agent tool transcripts;
    without gluing, reorder would emit ``assistant(tool_calls)`` then the root
    text assistant and leave the tool results stranded (provider 400).
    """
    if not out:
        return out

    result: List[Tuple[Any, "Message", bool]] = []
    # Each with the tool results that follow it, so they stay together.
    pending_pre_user_assistants: List[Tuple[Tuple[Any, "Message", bool], List[Tuple[Any, "Message", bool]]]] = []
    i = 0
    n = len(out)

    while i < n:
        role = getattr(out[i][1], "role", None)
        if role == "assistant" and not result:
            # Assistant-only sub-agent rows can precede the first user row
            # (their sequence is reserved first): attach them to that turn.
            entry, attached = out[i], []
            i += 1
            if _message_has_tool_calls(entry[1]):
                while i < n and getattr(out[i][1], "role", None) == "tool":
                    attached.append(out[i])
                    i += 1
            pending_pre_user_assistants.append((entry, attached))
            continue
        if role != "user":
            result.append(out[i])
            i += 1
            continue

        user_message = out[i][1]
        user_content = (getattr(user_message, "content", "") or "").strip()
        result.append(out[i])
        i += 1

        # Each entry is (assistant_tuple, attached_tool_tuples).
        root_entries: List[
            Tuple[Tuple[Any, "Message", bool], List[Tuple[Any, "Message", bool]]]
        ] = [(e, tools) for e, tools in pending_pre_user_assistants if e[2]]
        non_root_entries: List[
            Tuple[Tuple[Any, "Message", bool], List[Tuple[Any, "Message", bool]]]
        ] = [(e, tools) for e, tools in pending_pre_user_assistants if not e[2]]
        pending_pre_user_assistants = []
        while i < n:
            erole = getattr(out[i][1], "role", None)
            if erole == "assistant":
                assistant_entry = out[i]
                i += 1
                attached_tools: List[Tuple[Any, "Message", bool]] = []
                if _message_has_tool_calls(assistant_entry[1]):
                    while i < n and getattr(out[i][1], "role", None) == "tool":
                        attached_tools.append(out[i])
                        i += 1
                bucket = root_entries if assistant_entry[2] else non_root_entries
                bucket.append((assistant_entry, attached_tools))
            elif (erole == "user" and not is_inbox_message(out[i][1]) and not is_inbox_message(user_message)
                  and (getattr(out[i][1], "content", "") or "").strip() == user_content):
                # Nested rows can repeat the same user text inside one logical turn.
                i += 1
            else:
                break

        for assistant_entry, attached_tools in non_root_entries + root_entries:
            result.append(assistant_entry)
            result.extend(attached_tools)

    # No user ever appeared; keep any buffered assistant rows in original order.
    for entry, attached in pending_pre_user_assistants:
        result.append(entry)
        result.extend(attached)
    return result


def _without_repeated_steps(out: List[Tuple[Any, "Message", bool]],
                            conversation_id: str) -> List[Tuple[Any, "Message", bool]]:
    """``out`` without a sub-agent run's calls that an earlier row holds already, with their results.

    A resumed run whose earlier rows could not be read stores the calls it repeats a second time
    (``transcript_storage.not_stored_yet``), and a provider refuses two calls with one id. A call is left out
    only when an earlier row has its id, tool, arguments and result, so nothing the model read is lost: the same
    call made again with another result is a call of its own.
    """
    earlier: set = set()
    in_row: set = set()
    row: Any = None
    kept: List[Tuple[Any, "Message", bool]] = []
    dropped = 0
    i, n = 0, len(out)
    while i < n:
        entry = out[i]
        message = entry[1]
        metadata = getattr(message, "metadata", None) or {}
        if metadata.get(TURN_SEQUENCE_KEY) != row:
            row = metadata.get(TURN_SEQUENCE_KEY)
            earlier |= in_row
            in_row = set()
        calls = (getattr(message, "tool_calls_canonical", None) or []) if metadata.get(RUN_STEP_KEY) else []
        i += 1
        if getattr(message, "role", None) != "assistant" or not calls:
            kept.append(entry)
            continue
        results: List[Tuple[Any, "Message", bool]] = []
        while i < n and getattr(out[i][1], "role", None) == "tool":
            results.append(out[i])
            i += 1
        text = {getattr(r[1], "tool_call_id", None): getattr(r[1], "content", None) for r in results}
        keys = {call.call_id: (call.call_id, call.tool_name, call.arguments_json, text.get(call.call_id))
                for call in calls}
        repeated = {call_id for call_id, key in keys.items() if call_id in text and key in earlier}
        in_row |= set(keys.values())
        if not repeated:
            kept.append(entry)
            kept.extend(results)
            continue
        dropped += len(repeated)
        left = [call for call in calls if call.call_id not in repeated]
        if left:
            kept.append((entry[0], message.model_copy(update={"tool_calls_canonical": left}), entry[2]))
            kept.extend(r for r in results if getattr(r[1], "tool_call_id", None) not in repeated)
    if dropped:
        logger.warning("transcript_replay_repeated_calls_left_out", conversation_id=conversation_id, calls=dropped)
    return kept


def _rows_by_sequence(rows: List[Any]) -> List[Any]:
    """Transcript rows in ``metadata.sequence`` order; a row without a valid sequence is skipped and logged."""
    sequenced = []
    for row in rows:
        seq: Any = (getattr(row, "metadata", {}) or {}).get("sequence")
        try:
            sequenced.append((int(seq), row))
        except (TypeError, ValueError):
            logger.warning("transcript_replay_row_without_sequence", memory_id=getattr(row, "id", None), sequence=seq)
    return [row for _seq, row in sorted(sequenced, key=lambda pair: pair[0])]


def _rows_from_block_start(rows: List[Any], turns: int, block: int) -> List[Any]:
    """Rows (in sequence order) from a start that moves in blocks: the newest ``turns`` and fewer than ``block`` more.

    The start is the newest sequence less ``turns`` - 1, rounded down to a
    multiple of ``block``, so it stays the same for ``block`` turns in a row.
    """
    if not rows:
        return rows
    sequences = [int((getattr(row, "metadata", {}) or {})["sequence"]) for row in rows]
    start = max(0, (sequences[-1] - turns + 1) // block * block)
    return [row for row, seq in zip(rows, sequences) if seq >= start]


def get_conversation_history_from_transcripts(
    motet: Any,
    conversation_id: str,
    *,
    limit: int = 250,
    block_start_turns: Optional[int] = None,
) -> List[Tuple[Any, "Message"]]:
    """
    Recall and render canonical conversation_transcript memories to (created_at, Message) list.

    Each stored memory holds only this turn's delta (new user + tool calls + assistant);
    system messages are never stored. Messages are concatenated in order to form
    a single linear history.

    Returns chronological list of (created_at, message) where created_at is the
    transcript memory's created_at (same for all messages from that turn). Callers
    can use messages only (prepare_context) or format created_at for API (conversation_get).

    ``limit`` counts turns (transcript rows). With ``block_start_turns`` the
    rows start where ``_rows_from_block_start`` puts it: at least that many
    of the newest turns, from a start that moves in blocks of
    ``HISTORY_START_BLOCK`` (``limit`` must reach the block's end).
    """
    if not motet or not getattr(motet, "memory", None) or not hasattr(motet.memory, "recall_conversation"):
        return []

    memories = motet.memory.recall_conversation(
        conversation_id=conversation_id,
        types=["conversation_transcript"],
        limit=limit,
    )
    if not memories:
        return []

    memories = _rows_by_sequence(memories)
    if block_start_turns:
        memories = _rows_from_block_start(memories, block_start_turns, HISTORY_START_BLOCK)
    return render_transcript_rows(motet, conversation_id, memories)


def get_conversation_turns_between(motet: Any, conversation_id: str, first: int,
                                   last: int) -> List[Tuple[Any, "Message"]]:
    """The conversation's turns ``first`` to ``last`` (by sequence) rendered as the history renders them.

    One read of the turns index's range (``conversation_turns_between``);
    empty when the context has no memory or the range is empty.
    """
    memory = getattr(motet, "memory", None) if motet else None
    if memory is None or last < first:
        return []
    rows = memory.conversation_turns_between(conversation_id=conversation_id, first=first, last=last,
                                             motet_context=motet)
    return render_transcript_rows(motet, conversation_id, _rows_by_sequence(list(rows or [])))


#: Turns on a page of a conversation when the caller names none, and the most one page holds.
DEFAULT_PAGE_TURNS = 50
MAX_PAGE_TURNS = 200
#: Rows read at a time when a page's edge falls on a sub-agent's row and reads back to its turn's own row.
_PAGE_EDGE_TURNS = 10


def parse_page_cursor(cursor: Optional[str]) -> Optional[int]:
    """The sequence a page cursor names (the page holds turns below it), or None for the newest page.

    Raises ``ValueError`` for a cursor no page returned.
    """
    if cursor is None or str(cursor).strip() == "":
        return None
    text = str(cursor).strip()
    if not text.isdigit():
        raise ValueError(f"Not a conversation page cursor: {text[:40]!r}")
    return int(text)


def get_conversation_page(motet: Any, conversation_id: str, *, cursor: Optional[str] = None,
                          page_turns: int = DEFAULT_PAGE_TURNS) -> Tuple[List[Tuple[Any, "Message"]], Optional[str]]:
    """A page of the conversation's turns, rendered, and the cursor of the page before it (None at its start).

    The newest page when ``cursor`` is None; otherwise the ``page_turns``
    turns before the turn the cursor names. One reverse range read of the
    turns index. The cursor is the oldest turn's sequence on the page.
    A page does not start on a sub-agent's row (``root_turn`` false: a
    panel agent's reply, stored as a row of its own after the turn's row):
    it reads back to the turn's own row, so a turn is never split between
    two pages. A page can show fewer turns than it read: spawn-child rows
    are left out of a parent conversation, as in every read.
    """
    memory = getattr(motet, "memory", None) if motet else None
    if memory is None:
        return [], None
    before = parse_page_cursor(cursor)
    count = max(1, min(int(page_turns), MAX_PAGE_TURNS))

    def read(before_sequence: Optional[int], turns: int) -> Tuple[List[Any], bool]:
        rows, more = memory.conversation_turns_page(conversation_id=conversation_id, before=before_sequence,
                                                    count=turns, motet_context=motet)
        return _rows_by_sequence(list(rows or [])), more

    def sub_agent_row(row: Any) -> bool:
        return (getattr(row, "metadata", {}) or {}).get("root_turn") is False

    rows, more = read(before, count)
    while more and rows and sub_agent_row(rows[0]):
        older, older_more = read(int((getattr(rows[0], "metadata", {}) or {})["sequence"]), _PAGE_EDGE_TURNS)
        if not older:
            break
        start = len(older) - 1
        while start > 0 and sub_agent_row(older[start]):
            start -= 1
        rows = older[start:] + rows
        more = older_more or start > 0
    next_cursor = None
    if more and rows:
        next_cursor = str(int((getattr(rows[0], "metadata", {}) or {})["sequence"]))
    return render_transcript_rows(motet, conversation_id, rows), next_cursor


def render_transcript_rows(motet: Any, conversation_id: str, memories: List[Any]) -> List[Tuple[Any, "Message"]]:
    """Transcript rows (in sequence order) rendered to ``(created_at, Message)``, in the order a model replays them."""
    from .transcript_codec import deserialize_transcript_items
    from .transcript_rendering import render_transcript_items_to_messages
    from ..tools.arguments_offload import hydrate_transcript_tool_arguments

    out: List[Tuple[Any, Message, bool]] = []
    if not memories:
        return []
    provider_name = "openai"
    if getattr(motet, "stack", None) and getattr(motet.stack, "config", None):
        provider_name = getattr(motet.stack.config, "model_provider", None) or provider_name
    provider_name = str(provider_name)

    artifact_store = getattr(motet, "artifact_store", None)
    from motet.core.agents import CORE_SUBAGENT_ID
    from motet.core.conversations.lineage import is_child_conversation_id

    viewing_isolated_child = is_child_conversation_id(
        conversation_id,
        tenant_id=normalize_tenant_id(getattr(motet, "tenant_id", None)) or None,
    )

    def _fetch_tool_arguments(artifact_id: str) -> Any:
        if artifact_store is None or not hasattr(artifact_store, "get"):
            return None
        # The context's store is already bound to this tenant, principal and project.
        return artifact_store.get(artifact_id)

    unreadable_turns = 0
    for m in memories:
        created_at = getattr(m, "created_at", None)
        md = getattr(m, "metadata", {}) or {}
        raw_items = md.get("items")
        if not raw_items:
            continue
        if (
            not viewing_isolated_child
            and str(md.get("agent_id") or "").strip() == CORE_SUBAGENT_ID
        ):
            continue
        memory_id = getattr(m, "id", None)
        try:
            items = deserialize_transcript_items(raw_items)
        except _TURN_DECODE_ERRORS as e:
            unreadable_turns += 1
            out.append(_unreadable_turn(created_at, memory_id, e))
            continue
        # A store error (an arguments artifact that does not open, Valkey or
        # S3 unreachable) raises here and fails this read, which can be
        # retried; it is never read as a turn that is not there.
        items = hydrate_transcript_tool_arguments(
            items,
            fetch_arguments=_fetch_tool_arguments,
        )
        turn_out: List[Tuple[Any, Message, bool]] = []
        try:
            turn_aid = md.get("agent_id")
            turn_aid_str = str(turn_aid).strip() if turn_aid else None
            root_agent_id = str(md.get("root_agent_id") or "").strip()
            parent_agent_id = str(md.get("parent_agent_id") or "").strip()
            root_turn_raw = md.get("root_turn")
            msgs = render_transcript_items_to_messages(
                items,
                provider_name=provider_name,
                turn_agent_id=turn_aid_str or None,
            )
            row_thinking = str(md.get("thinking_text") or "").strip()
            _stamp_thinking_on_assistant(msgs, row_thinking, md.get("thinking_ms"))
            row_summaries = (
                _coerce_row_tool_summaries(md.get("tool_summaries"))
                if "tool_summaries" in md
                else []
            )
            _stamp_tool_summaries_on_assistant(msgs, row_summaries)
            from motet.core.conversations.transcript_storage import (
                coerce_display_citations,
                coerce_display_media,
                coerce_model_calls,
            )

            _stamp_list_on_assistant(msgs, "model_calls", coerce_model_calls(md.get("model_calls")))
            _stamp_list_on_assistant(msgs, "media", coerce_display_media(md.get("media")))
            _stamp_list_on_assistant(msgs, "citations", coerce_display_citations(md.get("citations")))
            _stamp_cost_on_assistant(msgs, md.get("cost_usd"))
            _stamp_history_sent_on_assistant(msgs, md.get("history_sent"))
            from motet.core.conversations.transcript_storage import coerce_spawn_children

            _stamp_spawn_children_on_assistant(msgs, coerce_spawn_children(md.get("spawn_children")))
            turn_sequence = int(md["sequence"])
            for msg in msgs:
                msg.metadata = {**(getattr(msg, "metadata", None) or {}), TURN_SEQUENCE_KEY: turn_sequence}
                role = getattr(msg, "role", None)
                msg_agent_id = str(getattr(msg, "agent_id", "") or "").strip()
                if not msg_agent_id:
                    msg_agent_id = turn_aid_str or ""
                if parent_agent_id and role == "assistant":
                    msg.parent_agent_id = parent_agent_id
                if root_turn_raw is None:
                    root_assistant_candidate = bool(
                        role == "assistant"
                        and root_agent_id
                        and msg_agent_id
                        and root_agent_id == msg_agent_id
                    )
                else:
                    root_assistant_candidate = bool(role == "assistant" and bool(root_turn_raw))
                turn_out.append((created_at, msg, root_assistant_candidate))
        except _TURN_DECODE_ERRORS as e:
            unreadable_turns += 1
            out.append(_unreadable_turn(created_at, memory_id, e))
            continue
        out.extend(turn_out)

    if unreadable_turns:
        logger.warning(
            "transcript_replay_unreadable_turns",
            conversation_id=conversation_id,
            unreadable_turns=unreadable_turns,
        )
    out = _order_turn_messages(_without_repeated_steps(out, conversation_id))
    return [(created_at, msg) for created_at, msg, _ in out]


def merge_conversation_history(
    current_messages: List[Any],
    history_messages: List[Any],
) -> List[Any]:
    """The stored history, then the request's system messages and its new turn.

    Used by prepare_context. When the conversation has stored turns they are
    its history, whole and in order. From the request it keeps every system
    message (system messages are never stored) and its new turn: the
    messages after the last assistant message that comes before its last
    user message. A request that ends with an assistant message (a reply the
    client started, "prefill") keeps it after its user message. The
    request's earlier user, assistant and tool messages are a client's copy
    of turns already stored (an OpenAI-compatible client sends the whole
    conversation each time) and are dropped; nothing is matched by text, so
    a message the person repeats keeps its earlier copy and the history's
    start stays the same from turn to turn. A client's edit or deletion of
    an earlier message does not change the stored history. With no stored
    history the request is the conversation and is used as sent.
    """
    if not history_messages:
        return list(current_messages)
    roles = [getattr(msg, "role", None) for msg in current_messages]
    last_user = max((i for i, role in enumerate(roles) if role == "user"), default=len(roles))
    turn_start = max((i for i, role in enumerate(roles[:last_user]) if role == "assistant"), default=-1) + 1
    new_turn = [
        msg for i, msg in enumerate(current_messages)
        if i >= turn_start or roles[i] == "system"
    ]
    return list(history_messages) + new_turn


#: What the agent wrote before its tool calls, on the reply's row: the person
#: saw it streamed, so conversation GET shows it above the reply. The model is
#: sent the reply without it.
TEXT_BEFORE_TOOLS_KEY = "text_before_tools"


def stamp_text_before_tools(metadata: MutableMapping[str, Any], texts: Sequence[str]) -> None:
    """Record on the turn's command ``metadata`` what its reply's row shows above the reply."""
    if texts:
        metadata[TEXT_BEFORE_TOOLS_KEY] = list(texts)
    else:
        metadata.pop(TEXT_BEFORE_TOOLS_KEY, None)


def text_before_tools_metadata(metadata: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The stamp as the transcript's assistant metadata; empty when nothing was written before a tool call."""
    texts = (metadata or {}).get(TEXT_BEFORE_TOOLS_KEY)
    return {TEXT_BEFORE_TOOLS_KEY: list(texts)} if isinstance(texts, list) and texts else {}


def message_to_history_item(msg: Any, created_at: Any) -> dict | None:
    """
    Convert a Message and created_at to the API history item dict (content, role, created_at, attachments, agent_id, parent_agent_id, thinking_text, thinking_ms, model_calls, tool_summaries, media, cost_usd, history_sent, spawn_children, inbox, stopped).
    Returns None for anything but user and assistant messages (system prompts, skill text and
    tool results never reach a client) and for assistant messages that are only tool-call
    placeholders (empty content + tool_calls) with no display thinking, so the UI can skip them.
    """
    if getattr(msg, "role", None) not in HISTORY_ROLES:
        return None
    if (getattr(msg, "metadata", None) or {}).get(RUN_STEP_KEY) and not _display_thinking_text(msg):
        return None  # a step of a sub-agent's run, kept for its later turns: the reply shows what it said
    sent = (getattr(msg, "metadata", None) or {}).get(INBOX_METADATA_KEY) or {}
    if sent.get("sender") == SENDER_RUNTIME:
        return None  # the result of work the turn had started: its card shows it
    created_str = (
        created_at.isoformat()
        if hasattr(created_at, "isoformat")
        else str(created_at) if created_at is not None else ""
    )
    item: dict = {
        "content": getattr(msg, "content", "") or "",
        "role": getattr(msg, "role"),
        "created_at": created_str,
    }
    if item["role"] == "user":
        from motet.core.orchestration.turn.asks import without_mention_note

        item["content"] = without_mention_note(str(item["content"]))
    else:
        earlier = text_before_tools_metadata(getattr(msg, "metadata", None)).get(TEXT_BEFORE_TOOLS_KEY)
        if earlier:  # paragraphs, as the stream showed them
            item["content"] = "\n\n".join(t for t in (*earlier, str(item["content"])) if str(t).strip())
    brief = (getattr(msg, "metadata", None) or {}).get(BRIEF_METADATA_KEY)
    if isinstance(brief, dict):
        item["content"] = without_note(item["content"])
        item["brief"] = {"from_conversation_id": str(brief.get("from_conversation_id") or "")}
    attachments = []
    seen_ids: set = set()
    # Add from content_parts first, but skip image parts so we don't double-show the same
    # image: the message can have both content_parts (e.g. MediaPart with derived artifact_id)
    # and attachments (original upload). We only emit images from attachments below.
    for part in getattr(msg, "content_parts", None) or []:
        aid = getattr(part, "artifact_id", None)
        mime = getattr(part, "mime_type", None)
        if not aid or not mime or aid in seen_ids:
            continue
        mime_str = (mime or "").lower()
        if mime_str.startswith("image/"):
            continue  # Skip image parts; they are represented in msg.attachments (avoids duplicate render)
        seen_ids.add(aid)
        attachments.append({
            "artifact_id": aid,
            "content_type": mime,
            "filename": getattr(part, "media_type", "attachment"),
            "bytes": 0,
        })
    def _safe_int_bytes(value: Any) -> int:
        try:
            return int(value or 0)
        except Exception:
            return 0

    # Determine once whether this message has at least one real image attachment.
    # If true, placeholder image entries should always be dropped regardless of ordering.
    has_real_image_attachment = False
    for att in getattr(msg, "attachments", None) or []:
        if not isinstance(att, dict):
            continue
        ctype = str(att.get("content_type") or att.get("content-type") or "").lower()
        filename = str(att.get("filename") or "").strip().lower()
        bytes_val = _safe_int_bytes(att.get("bytes", 0))
        if ctype.startswith("image/") and not (bytes_val == 0 and filename in ("", "image")):
            has_real_image_attachment = True
            break
    for att in getattr(msg, "attachments", None) or []:
        if not isinstance(att, dict):
            continue
        aid = att.get("artifact_id")
        ctype = str(att.get("content_type") or att.get("content-type") or "")
        if not aid or aid in seen_ids:
            continue
        filename = str(att.get("filename") or "attachment")
        bytes_val = _safe_int_bytes(att.get("bytes", 0))
        # Skip placeholder image entries (0 bytes, generic "image" name) when we already
        # have a real image for this message — avoids double render when backend stores
        # both a derived/placeholder and the original upload.
        ctype_lc = str(ctype or "").lower()
        is_placeholder_image = (
            ctype_lc.startswith("image/")
            and bytes_val == 0
            and (filename or "").strip().lower() in ("", "image")
        )
        if is_placeholder_image and has_real_image_attachment:
            continue
        seen_ids.add(aid)
        attachments.append({
            "artifact_id": aid,
            "content_type": ctype or "application/octet-stream",
            "filename": filename,
            "bytes": bytes_val,
        })
    if attachments:
        item["attachments"] = attachments
    aid = getattr(msg, "agent_id", None)
    if aid:
        item["agent_id"] = aid
    parent_aid = getattr(msg, "parent_agent_id", None)
    if parent_aid:
        item["parent_agent_id"] = parent_aid
    thinking_text = _display_thinking_text(msg)
    meta = getattr(msg, "metadata", None) or {}
    from motet.core.conversations.transcript_storage import display_thinking_fields

    item.update(display_thinking_fields(thinking_text, meta.get("thinking_ms") if isinstance(meta, dict) else None))
    from motet.core.conversations.transcript_storage import coerce_model_calls

    model_calls = coerce_model_calls(meta.get("model_calls") if isinstance(meta, dict) else None)
    if model_calls:
        item["model_calls"] = model_calls
    summaries = _coerce_row_tool_summaries(meta.get("tool_summaries") if isinstance(meta, dict) else None)
    if summaries:
        item["tool_summaries"] = summaries
    from motet.core.conversations.transcript_storage import coerce_display_media

    media = coerce_display_media(meta.get("media") if isinstance(meta, dict) else None)
    if media:
        item["media"] = media
    from motet.core.conversations.transcript_storage import coerce_display_citations

    citations = coerce_display_citations(meta.get("citations") if isinstance(meta, dict) else None)
    if citations:
        item["citations"] = citations
    from motet.core.conversations.transcript_storage import coerce_cost_usd

    cost_usd = coerce_cost_usd(meta.get("cost_usd") if isinstance(meta, dict) else None)
    if cost_usd is not None:
        item["cost_usd"] = cost_usd
    from motet.core.conversations.history_sent import coerce_history_sent

    history_sent = coerce_history_sent(meta.get("history_sent") if isinstance(meta, dict) else None)
    if history_sent is not None:
        item["history_sent"] = history_sent
    from motet.core.conversations.transcript_storage import coerce_spawn_children

    spawn_children = coerce_spawn_children(meta.get("spawn_children") if isinstance(meta, dict) else None)
    if spawn_children:
        item["spawn_children"] = spawn_children
    joined = meta.get(INBOX_METADATA_KEY) if isinstance(meta, dict) and item["role"] == "user" else None
    if isinstance(joined, dict):
        # Sent while the turn ran (or to one that ended before it could answer: ``answered`` false).
        if joined.get("sender") == SENDER_PARENT:
            from motet.core.orchestration.turn.turn_inbox import PARENT_NOTE

            item["content"] = str(item["content"]).removeprefix(PARENT_NOTE).lstrip()  # for the model: the UI labels it
        item["inbox"] = {"sender": joined.get("sender"), "message_id": joined.get("message_id"),
                         "sent_at": joined.get("sent_at"), "answered": joined.get("answered") is not False}
        if joined.get("sender") == SENDER_AGENT:
            # Another conversation's ask: what it asked, and which one, without what was written for the model.
            item["content"] = str(joined.get("text") or item["content"])
            item["inbox"]["from_conversation_id"] = str(joined.get("from_conversation_id") or "")
            item["inbox"]["from_title"] = str(joined.get("from_title") or "")
    if item["role"] == "assistant" and isinstance(meta, dict) and meta.get("stopped") is True:
        item["stopped"] = True  # the person stopped the turn; the reply is what had streamed
    if (
        item["role"] == "assistant"
        and not (item.get("content") or "").strip()
        and _message_has_tool_calls(msg)
        and not thinking_text
    ):
        return None
    return item


class RootTurnTail(NamedTuple):
    """What the conversation's newest root turn left for the next one.

    ``assistant_metadata`` is the metadata stored on that turn's assistant
    message (the pending-action marker, the active skill ids); ``timestamp``
    is its transcript row's. Empty when there is no such turn.
    """

    assistant_metadata: Dict[str, Any]
    timestamp: Optional[float]


EMPTY_ROOT_TURN_TAIL = RootTurnTail({}, None)


# The turns a turn's history starts from: at least the newest TURN_HISTORY_ENTRIES, from a start that moves in
# blocks of HISTORY_START_BLOCK turns, so the history's start (a provider's cached prefix) stays put between blocks.
TURN_HISTORY_ENTRIES = 100
HISTORY_START_BLOCK = 20
# What a turn reads for its history and its tail: enough turns for any start of the block.
TURN_HISTORY_READ = TURN_HISTORY_ENTRIES + HISTORY_START_BLOCK - 1


def warm_turn_history(motet: Any, conversation_id: Optional[str]) -> None:
    """Read the conversation's newest ``TURN_HISTORY_READ`` turns once, for a turn's later reads to share.

    Inside ``conversation_reads_once`` (the turn) the tail below and
    prepare_context's history are served from this read. Best-effort, as the
    tail is: a failed read logs a warning and the later reads read for
    themselves.
    """
    memory = getattr(motet, "memory", None)
    if not conversation_id or memory is None or not hasattr(memory, "recall_conversation"):
        return
    try:
        memory.recall_conversation(conversation_id=conversation_id, types=["conversation_transcript"],
                                   limit=TURN_HISTORY_READ)
    except Exception as exc:
        logger.warning("turn_history_warm_failed", conversation_id=conversation_id, error=str(exc),
                       error_type=type(exc).__name__)


def load_root_turn_tail(motet: Any, conversation_id: Optional[str]) -> RootTurnTail:
    """The newest root-turn row's assistant metadata, read once at the start of a turn.

    Reads the newest transcript rows, skips sub-agent rows (``root_turn``
    False) and rows without an assistant message. Best-effort: a failed read
    logs a warning and returns the empty tail, so the turn runs as one with
    nothing carried forward.
    """
    memory = getattr(motet, "memory", None)
    if not conversation_id or memory is None or not hasattr(memory, "recall_conversation"):
        return EMPTY_ROOT_TURN_TAIL
    try:
        rows = memory.recall_conversation(
            conversation_id=conversation_id,
            types=["conversation_transcript"],
            limit=25,
        ) or []
    except Exception as exc:
        logger.warning(
            "root_turn_tail_load_failed",
            conversation_id=conversation_id,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return EMPTY_ROOT_TURN_TAIL
    for row in reversed(_rows_by_sequence(list(rows))):
        md = getattr(row, "metadata", {}) or {}
        if not isinstance(md, dict) or md.get("root_turn") is False:
            continue
        items = md.get("items")
        if not isinstance(items, list):
            continue
        for raw in reversed(items):
            # Discriminator format from transcript_codec.serialize_transcript_item.
            if isinstance(raw, dict) and raw.get("_type") == "message" and raw.get("role") == "assistant":
                ts = md.get("timestamp")
                return RootTurnTail(
                    dict(raw.get("metadata") or {}),
                    float(ts) if isinstance(ts, (int, float)) else None,
                )
    return EMPTY_ROOT_TURN_TAIL


__all__ = [
    "DEFAULT_PAGE_TURNS",
    "HISTORY_ROLES",
    "MAX_PAGE_TURNS",
    "get_conversation_page",
    "parse_page_cursor",
    "get_conversation_history_from_transcripts",
    "EMPTY_ROOT_TURN_TAIL",
    "RootTurnTail",
    "load_root_turn_tail",
    "merge_conversation_history",
    "message_to_history_item",
]
