"""
Motet - Canonical Transcript Codec

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    Utilities for serializing and deserializing canonical conversation transcripts for
    cross-turn replay (impl-070), aligned with (tool invocation transcripts)
    and (provider-agnostic protocol).

    We store a canonical transcript as an ordered list of TranscriptItem objects:
    - Message
    - ToolCallRequest
    - ToolCallResult

    The codec produces JSON-serializable dicts with a small discriminator field so that
    the transcript can be persisted inside MemoryItem.metadata and reconstructed later.
    build_transcript_items_for_turn() builds the ordered TranscriptItem list for one
    turn (messages + tool invocations + assistant reply) for finalize_turn.

Dependencies:
    - motet.core.types: Message, ToolCallRequest, ToolCallResult, TranscriptItem
    - motet.core.tools.tool_transcripts: ToolInvocation, ToolInvocationStatus
    - motet.core.tools.result_formatting: the note beside a result the history holds only a preview of
    - pydantic: model_dump / model_validate

Usage:
    from motet.core.conversations.transcript_codec import (
        serialize_transcript_items, deserialize_transcript_items,
        build_transcript_items_for_turn,
    )

    payload = serialize_transcript_items(items)
    items2 = deserialize_transcript_items(payload)

Notes:
    - A tool result is kept whole when it is short (``result``); a longer one
      is its preview with a ``note`` that says it is cut and how to get the
      rest (``artifact_id`` when a copy is saved).
    - Fail-closed: invalid items are skipped during deserialization.
    - This codec is provider-agnostic; provider-specific rendering happens in transcript_rendering.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

import structlog
from pydantic import ValidationError

from ..types import (
    INBOX_METADATA_KEY, Message, ToolCallRequest, ToolCallResult, TranscriptItem, inbox_key, is_inbox_message,
)
from ..tools.result_formatting import cut_result_note
from ..tools.tool_transcripts import ToolInvocation, ToolInvocationStatus

logger = structlog.get_logger(__name__)


_TYPE_KEY = "_type"
_TYPE_MESSAGE = "message"
_TYPE_TOOL_CALL_REQUEST = "tool_call_request"
_TYPE_TOOL_CALL_RESULT = "tool_call_result"


def serialize_transcript_item(item: TranscriptItem) -> Dict[str, Any]:
    """Serialize a single TranscriptItem to a JSON-serializable dict."""
    if isinstance(item, Message):
        return {_TYPE_KEY: _TYPE_MESSAGE, **item.model_dump(mode="json", exclude_none=True)}
    if isinstance(item, ToolCallRequest):
        return {_TYPE_KEY: _TYPE_TOOL_CALL_REQUEST, **item.model_dump(mode="json", exclude_none=True)}
    if isinstance(item, ToolCallResult):
        return {_TYPE_KEY: _TYPE_TOOL_CALL_RESULT, **item.model_dump(mode="json", exclude_none=True)}
    # Should not happen given TranscriptItem union, but keep fail-closed behavior.
    return {_TYPE_KEY: "unknown"}


def serialize_transcript_items(items: List[TranscriptItem]) -> List[Dict[str, Any]]:
    """Serialize a list of TranscriptItem objects to JSON-serializable dicts."""
    out: List[Dict[str, Any]] = []
    for it in items or []:
        try:
            out.append(serialize_transcript_item(it))
        except Exception as e:
            logger.warning("transcript_item_serialize_failed", error=str(e), item_type=type(it).__name__)
    return out


def deserialize_transcript_item(raw: Dict[str, Any]) -> TranscriptItem | None:
    """Deserialize a TranscriptItem dict (as produced by serialize_transcript_item)."""
    if not isinstance(raw, dict):
        return None

    t = raw.get(_TYPE_KEY)
    payload = {k: v for k, v in raw.items() if k != _TYPE_KEY}
    try:
        if t == _TYPE_MESSAGE:
            return Message.model_validate(payload)
        if t == _TYPE_TOOL_CALL_REQUEST:
            return ToolCallRequest.model_validate(payload)
        if t == _TYPE_TOOL_CALL_RESULT:
            return ToolCallResult.model_validate(payload)
    except Exception as e:
        logger.warning("transcript_item_deserialize_failed", error=str(e), item_type=str(t))
        return None
    return None


def deserialize_transcript_items(raw_items: Any) -> List[TranscriptItem]:
    """Deserialize a list of TranscriptItem dicts back into canonical objects (best-effort)."""
    if not isinstance(raw_items, list):
        return []

    out: List[TranscriptItem] = []
    for raw in raw_items:
        it = deserialize_transcript_item(raw)
        if it is not None:
            out.append(it)
    return out


def build_transcript_items_for_turn(
    messages: List[Any],
    invocations: List[ToolInvocation],
    assistant_response: Optional[str] = None,
    *,
    agent_id: Optional[str] = None,
    pending_action: Optional[Dict[str, Any]] = None,
    assistant_metadata: Optional[Mapping[str, Any]] = None,
    joined: Sequence[Message] = (),
    ran: Optional[Sequence[Message]] = None,
) -> List[TranscriptItem]:
    """
    Build the ordered list of TranscriptItems for one turn (messages + tool calls + assistant reply).

    Used by finalize_turn to produce the payload stored as conversation_transcript.
    The caller provides the per-turn message subset to persist (for example: system on first
    turn + current user message), and this function appends tool invocations and assistant text.

    When ``agent_id`` is set (qualified registry id), it is stored on the final assistant
    ``Message`` (ADR-0083 attribution for canonical transcript replay).

    When ``pending_action`` is set (ADR-0121 marker dict), it is stored under
    ``metadata["pending_action"]`` on the final assistant ``Message`` so the next
    turn's routing can detect the pending confirmation.

    ``assistant_metadata`` is copied onto the same message's metadata first,
    for state the next turn reads from the latest root turn (the active
    skill ids).

    ``ran`` are a loop's own replies that called tools and their results,
    stored as they are by a caller that passes no invocations.

    ``joined`` are the messages people sent while the turn ran and the replies
    before the last one, in the order the loop had them. Each goes between the
    tool calls by the time the loop read it; one the turn never answered goes
    after the reply.
    """
    items: List[TranscriptItem] = []
    placed = [msg for msg in joined if msg.metadata[INBOX_METADATA_KEY].get("answered") is not False]
    unanswered = [msg for msg in joined if msg.metadata[INBOX_METADATA_KEY].get("answered") is False]
    for msg in (messages or []):
        if isinstance(msg, Message):
            items.append(msg)
        elif isinstance(msg, dict):
            try:
                items.append(Message.model_validate(msg))
            except ValidationError as e:
                logger.warning("transcript_turn_message_invalid", error=str(e))

    if invocations:
        invocations = sorted(
            invocations,
            key=lambda i: (i.started_at.timestamp() if i.started_at else 0.0, i.tool_call_index or 0),
        )
        for inv in invocations:
            started = inv.started_at.timestamp() if inv.started_at else 0.0
            while placed and float(placed[0].metadata[INBOX_METADATA_KEY].get("at") or 0.0) <= started:
                items.append(placed.pop(0))
            items.append(
                ToolCallRequest(
                    call_id=inv.tool_call_id,
                    tool_name=inv.tool_name,
                    arguments_json=inv.arguments_json,
                    arguments=None,
                    arguments_artifact_id=getattr(inv, "arguments_artifact_id", None),
                    tool_call_group_id=inv.tool_call_group_id,
                    tool_call_index=inv.tool_call_index,
                )
            )
            if inv.status == ToolInvocationStatus.SUCCESS:
                tool_output: Dict[str, Any] = (
                    {"result": inv.result_whole} if inv.result_whole is not None
                    else {"preview": inv.preview_observation}
                )
                if inv.result_cut:
                    tool_output["note"] = cut_result_note(inv.artifact_id)
                if inv.sub_agent_ids:
                    tool_output["sub_agent_conversation_ids"] = inv.sub_agent_ids
                tool_output["artifact_id"] = inv.artifact_id
                tool_output["provider"] = inv.provider
                # ADR-0113: persist artifact-backed media (e.g. generated images) so the
                # tool result references real artifacts on replay instead of a null id.
                if inv.result_media:
                    tool_output["media"] = inv.result_media
                items.append(
                    ToolCallResult(
                        call_id=inv.tool_call_id,
                        tool_name=inv.tool_name,
                        output=tool_output,
                        is_error=False,
                        tool_call_group_id=inv.tool_call_group_id,
                        tool_call_index=inv.tool_call_index,
                    )
                )
            else:
                error_output: Dict[str, Any] = {
                    "error": inv.result_whole or inv.error_summary or "Tool did not complete successfully.",
                    "provider": inv.provider,
                }
                if inv.result_cut:
                    error_output["note"] = cut_result_note(inv.artifact_id)
                    error_output["artifact_id"] = inv.artifact_id
                items.append(
                    ToolCallResult(
                        call_id=inv.tool_call_id,
                        tool_name=inv.tool_name,
                        output=error_output,
                        is_error=True,
                        error_type=inv.status.value if hasattr(inv.status, "value") else str(inv.status),
                        error_message=inv.error_summary,
                        tool_call_group_id=inv.tool_call_group_id,
                        tool_call_index=inv.tool_call_index,
                    )
                )

    if ran:
        # The run's messages hold the ones that joined it where the model read them.
        items.extend(ran)
        in_run = {inbox_key(m) for m in ran if is_inbox_message(m)}
        placed = [m for m in placed if inbox_key(m) not in in_run]
    items.extend(placed)
    if assistant_response:
        stored_metadata: Dict[str, Any] = dict(assistant_metadata or {})
        if pending_action:
            stored_metadata["pending_action"] = dict(pending_action)
        items.append(
            Message(
                role="assistant",
                content=assistant_response,
                agent_id=agent_id,
                metadata=stored_metadata,
            )
        )
    items.extend(unanswered)
    return items


__all__ = [
    "build_transcript_items_for_turn",
    "deserialize_transcript_item",
    "deserialize_transcript_items",
    "serialize_transcript_item",
    "serialize_transcript_items",
]
