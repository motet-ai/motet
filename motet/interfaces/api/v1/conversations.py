"""
Motet - Conversations API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Conversations API for the Motet. Provides REST endpoints
    for listing, retrieving, and clearing conversations for a principal in a tenant.
    The API is a thin layer: it invokes distributed conversation commands via the
    global invoker and maps command results to HTTP responses. A conversation
    whose stored transcript rows do not decrypt answers 500 ``record_unreadable``.

Dependencies:
    - fastapi: Web framework for REST API
    - motet.core.commands.builtin.conversation: conversations_list, conversation_get, conversation_clear, conversation_register
    - motet.core.workers: global_invoker

Usage:
    from motet.interfaces.api.v1.conversations import router
    app.include_router(router)

Notes:
    - List/get/clear delegate to conversation commands.
    - Get lists the caller's queued messages (``queue``); the ``queue`` routes change, delete or send one while it
      waits for its turn.
    - Commands run on workers with MEMORY_OPERATIONS capability.
    - List rejects unknown surface_id values and agents the principal
      cannot see. The agent is a core agent or one of a bundle the
      organization has installed, named by qualified id or alias
      (``agent_for_tenant``); when that cannot be read the answer is 503.
    - Get returns user and assistant history items only; system prompts,
      skill text and tool results are never returned. A turn's tools are the
      assistant item's ``tool_summaries`` (name, status, code, fixed preview
      on failure).
    - List and get always include parent_conversation_id (null for root chats).
    - Get includes the conversation's ``summary`` (sentences, fact ids, when written), or null.
    - List items carry ``memory_extraction`` (false after "don't remember this chat").
      Registry extras such as spawn_contract stay off the HTTP schema.
    - Failures are explicit (public error contract): a conversation id that
      was never created is 404 ``conversation_not_found``; another
      principal's is 403; when the backing command cannot run the answer is
      503 (or 504 on a timeout) with ``code`` and a retry hint. A failure is
      never an empty list or an empty history.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional
from uuid import uuid4

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..shared.auth import get_current_principal
from ..shared.errors import (
    PublicHTTPException,
    raise_for_dispatch_failure,
    raise_for_envelope_error,
)
from ..shared.identity import get_principal_context
from ..shared.models import PrincipalLabel, TurnCitation
from ..shared.scope import ManageAppScope, admin_project_scope, get_manage_app_scope
from ..shared.turn_delivery import delete_queued, edit_queued, send_queued
from ....core.commands.public_errors import (
    PublicErrorCode,
    envelope_error,
    public_error,
)
from ....core.conversations.inbox import Owner
from ....core.conversations.ownership import ConversationAccessDenied, require_not_owned_by_other_sync
from ....core.conversations.transcript_replay import DEFAULT_PAGE_TURNS, MAX_PAGE_TURNS, parse_page_cursor
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/conversations", tags=["conversations"])


def _enforce_list_scope(
    agent_id: Optional[str],
    surface_id: Optional[str],
    principal: Principal,
) -> tuple[str, Optional[str]]:
    """Validate agent visibility and surface catalog membership for list filters.

    The agent is one of the core agents or one of a bundle the organization
    has installed. Returns the qualified agent id and the validated surface
    id (or None). Reads Valkey for a bundle's agent: call it off the event loop.
    """
    from motet.core.agents import (
        agent_for_tenant,
        principal_may_access_agent,
    )

    try:
        qualified_id, agent_config = agent_for_tenant(agent_id, principal.tenant_id)
    except Exception as e:
        # Cannot tell whether the organization has the agent: 503, never "unknown agent".
        raise_for_dispatch_failure(e, operation="list_conversations_agent_lookup", agent_id=agent_id,
                                   tenant_id=principal.tenant_id)
    if agent_config is None:
        raise HTTPException(status_code=404, detail=f"Unknown agent: {qualified_id}")
    if not principal_may_access_agent(agent_config, list(principal.roles or []), tenant_id=principal.tenant_id):
        raise HTTPException(
            status_code=403,
            detail=f"Not authorized to list conversations for agent '{qualified_id}'",
        )

    if not surface_id:
        return qualified_id, None

    from ..shared.surfaces import require_catalog_surface

    return qualified_id, require_catalog_surface(surface_id, tenant_id=principal.tenant_id)


_ERROR_RESPONSES: Dict[Any, Dict[str, Any]] = {
    403: {"description": "Conversation owned by another principal"},
    404: {"description": "Conversation not found (code conversation_not_found)"},
    500: {"description": "A stored transcript row does not decrypt (code record_unreadable)"},
    503: {"description": "Conversation service unavailable; retry after Retry-After seconds"},
    504: {"description": "The conversation command timed out"},
}


async def _run_conversation_command(command: Any, *, operation: str, conversation_id: str = "") -> Dict[str, Any]:
    """Dispatch ``command`` and return its ``data``; raise the public error on any failure."""
    from ....core.workers import global_invoker

    try:
        global_invoker.initialize()
        result = await asyncio.to_thread(global_invoker.execute_command, command)
    except Exception as e:
        raise_for_dispatch_failure(e, operation=operation, conversation_id=conversation_id)

    failed = envelope_error(result)
    if failed is not None:
        # Ownership denials (issue #139) are 403, unknown ids 404, the rest 503.
        raise_for_envelope_error(*failed, operation=operation, conversation_id=conversation_id)

    payload = result.get("result") if isinstance(result, dict) and result.get("status") == "completed" else result
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise_for_dispatch_failure(
            RuntimeError(f"{operation} returned no data"),
            operation=operation,
            default=PublicErrorCode.INTERNAL_ERROR,
            conversation_id=conversation_id,
        )
    return data


def _distributed_command(
    factory: Callable[..., Any],
    *,
    task_id: str,
    conversation_id: str,
    data: BaseModel,
    project_id: str,
    tenant_id: str,
    principal_id: str,
) -> Any:
    """Instantiate a command from a @motet.command wrapper (extra kwargs are not on the inner callable's type)."""
    return factory(
        task_id=task_id,
        conversation_id=conversation_id,
        data=data,
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
    )


class ConversationParentage(BaseModel):
    """Parent pointer shared by list items and conversation detail."""

    parent_conversation_id: Optional[str] = Field(
        None,
        description=(
            "Immediate parent conversation id when this conversation is an "
            "isolated child (e.g. a spawn card). Null for root chats."
        ),
        json_schema_extra={"example": "conv-123"},
    )

    @field_validator("parent_conversation_id", mode="before")
    @classmethod
    def _blank_parent_to_none(cls, value: Any) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text or None


class ConversationItem(ConversationParentage):
    """Single conversation in the list response."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(..., description="Conversation ID", json_schema_extra={"example": "conv-123"})
    title: str = Field(..., description="Display title", json_schema_extra={"example": "New Chat"})
    created_at: float = Field(..., description="Creation timestamp (Unix)")
    updated_at: float = Field(..., description="Last update timestamp (Unix)")
    agent_id: Optional[str] = Field(None, description="Agent that owns this conversation (e.g. core.default)")
    surface_id: Optional[str] = Field(None, description="Surface/channel (e.g. demo_chat, ops_dashboard)")
    turn_agent_id: Optional[str] = Field(
        None,
        description=(
            "Agent that runs follow-up turns when it differs from the list-scope "
            "agent (e.g. core.subagent on a spawn child)."
        ),
    )
    memory_extraction: bool = Field(
        True,
        description=(
            "False when the person chose \"don't remember this chat\": no facts are "
            "extracted from it. Set with PUT /api/v1/memories/conversations/{id}/extraction."
        ),
        json_schema_extra={"example": True},
    )
    read_errors: Optional[Dict[str, str]] = Field(
        None,
        description=(
            "Parts of the row that are stored but could not be opened, by name (\"title\": "
            "\"record_unreadable\"); the title then reads \"Title can't be read\"."
        ),
        json_schema_extra={"example": None},
    )


UNREADABLE_TITLE = "Title can't be read"


def _conversation_item_from_row(raw: Any) -> ConversationItem:
    """Validate a registry row onto the list schema; extra registry keys are dropped."""
    row = dict(raw) if isinstance(raw, dict) else {}
    row.setdefault("id", "")
    if row.get("title") is None:
        row["title"] = UNREADABLE_TITLE if (row.get("read_errors") or {}).get("title") else "New Chat"
    if row.get("created_at") is None:
        row["created_at"] = 0
    if row.get("updated_at") is None:
        row["updated_at"] = 0
    return ConversationItem.model_validate(row)


class ConversationListResponse(BaseModel):
    """Response model for conversation list."""
    conversations: List[ConversationItem] = Field(
        ...,
        description="List of conversations for the principal in the tenant",
        json_schema_extra={"example": [{"id": "conv-123", "title": "New Chat", "created_at": 1700000000.0, "updated_at": 1700000000.0}]},
    )


class ConversationHistoryAttachment(BaseModel):
    """Single attachment on a history message (matches transcript replay / multimodal storage)."""

    model_config = ConfigDict(extra="ignore")

    artifact_id: str = Field(..., description="Artifact identifier", json_schema_extra={"example": "art-uuid-1"})
    content_type: str = Field(
        ...,
        description="MIME type",
        json_schema_extra={"example": "image/png"},
    )
    filename: str = Field(
        ...,
        description="Original filename",
        json_schema_extra={"example": "screenshot.png"},
    )
    size_bytes: int = Field(
        default=0,
        validation_alias="bytes",
        serialization_alias="bytes",
        description="Size in bytes",
        json_schema_extra={"example": 1024},
    )


class ConversationHistoryMedia(BaseModel):
    """Artifact-backed image produced this turn (same shape as the live end event)."""

    model_config = ConfigDict(extra="ignore")

    type: str = Field(
        default="media",
        description="Canonical part type",
        json_schema_extra={"example": "media"},
    )
    media_type: str = Field(
        default="image",
        description="Kind of media part",
        json_schema_extra={"example": "image"},
    )
    mime_type: str = Field(
        default="image/png",
        description="MIME type of the artifact",
        json_schema_extra={"example": "image/png"},
    )
    artifact_id: str = Field(
        ...,
        description="Stored tool artifact identifier",
        json_schema_extra={"example": "art-uuid-1"},
    )
    alt: Optional[str] = Field(
        default=None,
        description="Optional short label for the image",
        json_schema_extra={"example": "browser screenshot"},
    )


class ConversationModelCall(BaseModel):
    """One model call in a turn, as its activity row read; for chat reload."""

    label: str = Field(
        ...,
        description="The row's label, in plain words",
        json_schema_extra={"example": "Calling the model"},
    )
    status: str = Field(
        ...,
        description="done or failed",
        json_schema_extra={"example": "done"},
    )
    step: Optional[int] = Field(
        default=None,
        description="Loop round the call ran in (sidebar Step N)",
        json_schema_extra={"example": 1},
    )
    duration_ms: Optional[int] = Field(
        default=None,
        description="How long the call took, in milliseconds",
        json_schema_extra={"example": 1700},
    )
    model: Optional[str] = Field(
        default=None,
        description="The model that answered the call",
        json_schema_extra={"example": "claude-haiku-5-5"},
    )


class ConversationOffer(BaseModel):
    """A card offering a new chat, as ``core.start_conversation`` showed it."""

    offer_id: str = Field(..., description="Pass to POST /api/v1/conversations/{conversation_id}/start")
    title: str = Field(default="", description="The new chat's title", json_schema_extra={"example": "Boat insurance"})
    brief: str = Field(default="", description="What the new chat starts from, written by the agent")
    mode: str = Field(
        default="discuss",
        description="discuss opens the new chat for the person to write in; do also sends the brief as their message",
        json_schema_extra={"example": "discuss"},
    )


class ConversationToolSummary(BaseModel):
    """Short tool invocation for chat reload. No arguments or result body; a command's printed output's end."""

    tool_name: str = Field(
        ...,
        description="Registry tool name",
        json_schema_extra={"example": "core.web_search"},
    )
    label: Optional[str] = Field(
        default=None,
        description="The tool's plain-word row label, the one its tool_execution_started frame carried; absent when the tool has none",
        json_schema_extra={"example": "Reading a web page"},
    )
    status: str = Field(
        ...,
        description=("Invocation outcome (success, error or auth_required), as the tool's stream frame reported it; "
                     "no_result for a background call whose result the turn ended without"),
        json_schema_extra={"example": "success"},
    )
    code: Optional[str] = Field(
        default=None,
        description="Public error code for a failed call (tool_failed, timeout, ...), the same code its stream frame carried",
        json_schema_extra={"example": "timeout"},
    )
    preview: Optional[str] = Field(
        default=None,
        description="One-line result preview when available. For a failed call it is \"The tool '<name>' failed.\", never the error text",
        json_schema_extra={"example": "Found 3 pricing pages."},
    )
    step: Optional[int] = Field(
        default=None,
        description="Loop iteration this tool ran in, used to rebuild sidebar Step N",
        json_schema_extra={"example": 1},
    )
    duration_ms: Optional[int] = Field(
        default=None,
        description="Tool wall time in milliseconds when recorded",
        json_schema_extra={"example": 2364},
    )
    output: Optional[str] = Field(
        default=None,
        description="The end of what a command printed (stdout, then stderr), at most 16 KB, for a shell call",
        json_schema_extra={"example": "added 212 packages in 6s\n"},
    )
    conversation_offer: Optional[ConversationOffer] = Field(
        default=None,
        description="The new-chat card this call showed, for core.start_conversation",
    )


class ConversationBrief(BaseModel):
    """Marks a message that is the brief a new chat was started with."""

    from_conversation_id: str = Field(..., description="The conversation the agent wrote the brief in")


class ConversationStartedFrom(BaseModel):
    """The conversation this one was started from."""

    conversation_id: str = Field(..., description="Its id")
    title: Optional[str] = Field(default=None, description="Its title, when it has one")
    exists: bool = Field(default=True, description="False once it has been deleted")


class ConversationStartedChat(BaseModel):
    """A new chat one of this conversation's cards created."""

    offer_id: str = Field(..., description="The card's offer_id")
    conversation_id: str = Field(..., description="The conversation it created")
    exists: bool = Field(default=True, description="False once it has been deleted")


class ConversationStartRequest(BaseModel):
    """The person's click on a new-chat card."""

    offer_id: str = Field(..., min_length=1, max_length=64, description="The card's offer_id")
    title: str = Field(default="", max_length=200, description="The new chat's title",
                       json_schema_extra={"example": "Boat insurance"})
    brief: str = Field(
        default="", max_length=8000,
        description="For mode discuss: the brief written as the new chat's first message",
    )
    mode: Literal["discuss", "do"] = Field(
        default="discuss",
        description="discuss writes the brief and runs nothing; do writes nothing, and the caller sends the brief",
    )


class ConversationStartResponse(BaseModel):
    """The chat the card created."""

    conversation_id: str = Field(..., description="The new conversation's id")
    created: bool = Field(..., description="False when an earlier click had created it")
    agent_id: Optional[str] = Field(default=None, description="The agent it talks to, the original's",
                                    json_schema_extra={"example": "core.default"})


class ConversationSpawnChild(BaseModel):
    """Card pointer from a parent turn to an isolated spawn-child conversation."""

    model_config = ConfigDict(extra="allow")

    child_conversation_id: str = Field(
        ...,
        description="Isolated conversation id for the spawn child",
        json_schema_extra={"example": "iso-0f1e2d3c4b5a69788776655443322110"},
    )
    agent_id: Optional[str] = Field(
        default=None,
        description="Qualified spawn-child agent id used for live stream attribution",
        json_schema_extra={"example": "core.default.spawn-1"},
    )
    title: str = Field(
        ...,
        description="Display title from the spawn instruction",
        json_schema_extra={"example": "Find current pricing for the Acme enterprise tier"},
    )
    preview: Optional[str] = Field(
        default=None,
        description="Short preview of the child's first-turn reply",
        json_schema_extra={"example": "Enterprise list price is $12 per seat."},
    )
    cost_usd: Optional[float] = Field(
        default=None,
        description="Estimated USD for the child's first turn when priced",
        json_schema_extra={"example": 0.004},
    )
    thinking_text: Optional[str] = Field(
        default=None,
        description="Provider reasoning from the child's first turn, for parent-rail reload",
        json_schema_extra={"example": "Look up the published list price."},
    )
    thinking_ms: Optional[int] = Field(
        default=None,
        description="How long the child thought in its first turn, in milliseconds, when it was timed",
        json_schema_extra={"example": 3100},
    )
    model_calls: Optional[List[ConversationModelCall]] = Field(
        default=None,
        description="The child's first-turn model calls, for parent-rail reload",
    )
    tool_summaries: Optional[List[ConversationToolSummary]] = Field(
        default=None,
        description="Short tool name/status/preview rows from the child's first turn",
        json_schema_extra={
            "example": [{"tool_name": "core.web_search", "status": "success", "preview": "list price"}]
        },
    )


class ConversationHistorySent(BaseModel):
    """How much of the conversation an assistant turn's model was sent."""

    model_config = ConfigDict(extra="ignore")

    tokens: int = Field(
        ...,
        description="Estimated tokens of the history sent (characters / 4), the agent's instructions included",
        json_schema_extra={"example": 24100},
    )
    size: Optional[int] = Field(
        default=None,
        description="The turn's history size in tokens: the most history its model could be sent",
        json_schema_extra={"example": 80000},
    )
    limited_by: Optional[str] = Field(
        default=None,
        description=(
            "The limit that set the history size: setting, context_window, context_window_unknown, "
            "price_step, max_prompt_tokens or max_cost_usd"
        ),
        json_schema_extra={"example": "setting"},
    )
    turns_sent: Optional[int] = Field(
        default=None,
        description="Earlier turns of the conversation sent with this one",
        json_schema_extra={"example": 12},
    )
    turns_left_out: Optional[int] = Field(
        default=None,
        description="Earliest turns of the conversation not sent",
        json_schema_extra={"example": 0},
    )
    prompt_tokens: Optional[int] = Field(
        default=None,
        description="Prompt tokens of the turn's model calls, cached tokens included",
        json_schema_extra={"example": 51000},
    )
    cache_read_tokens: Optional[int] = Field(
        default=None,
        description="Of prompt_tokens, those read from the provider's prompt cache",
        json_schema_extra={"example": 49980},
    )


class ConversationInboxMark(BaseModel):
    """What the history says about a message that was sent while a turn was running, or asked by another chat."""

    sender: Optional[str] = Field(default=None, description=("Who sent it: ``person`` for the person in the chat, ``parent`` for the agent "
                                                              "that started this sub-agent, ``agent`` for the agent of another of the person's "
                                                              "conversations that asked this one"),
                                  json_schema_extra={"example": "person"})
    message_id: Optional[str] = Field(default=None, description="The id the chat request was answered with",
                                      json_schema_extra={"example": "msg-7f3a"})
    sent_at: Optional[float] = Field(default=None, description="When it was sent, in epoch seconds",
                                     json_schema_extra={"example": 1798000000.0})
    answered: bool = Field(default=True, description="False when the turn ended before the agent read it",
                           json_schema_extra={"example": True})
    from_conversation_id: Optional[str] = Field(default=None, description="With sender ``agent``: the conversation "
                                                                         "whose agent asked",
                                               json_schema_extra={"example": "conv-7f3a"})
    from_title: Optional[str] = Field(default=None, description="With sender ``agent``: that conversation's title",
                                      json_schema_extra={"example": "Quarterly numbers"})


class ConversationHistoryMessage(BaseModel):
    """One message in conversation history (canonical transcript replay shape)."""

    model_config = ConfigDict(extra="ignore")

    brief: Optional[ConversationBrief] = Field(
        default=None,
        description="Set on the first message of a chat started from another one: the agent's brief, not the person's words",
    )
    content: str = Field(
        default="",
        description="Message body text",
        json_schema_extra={"example": "Hello"},
    )
    role: Literal["user", "assistant"] = Field(
        ...,
        description="Message role (user|assistant). System prompts, skill text and tool results are never returned; an assistant's tools are its tool_summaries.",
        json_schema_extra={"example": "user"},
    )
    created_at: str = Field(
        ...,
        description="ISO 8601 timestamp when the message was stored",
        json_schema_extra={"example": "2026-03-22T12:00:00"},
    )
    attachments: Optional[List[ConversationHistoryAttachment]] = Field(
        default=None,
        description="Optional multimodal attachments",
    )
    agent_id: Optional[str] = Field(
        default=None,
        description="Qualified registry id of the agent that authored this message",
        json_schema_extra={"example": "core.default"},
    )
    parent_agent_id: Optional[str] = Field(
        default=None,
        description=(
            "Qualified registry id of the agent that started this loop when the author is nested"
        ),
        json_schema_extra={"example": "core.default"},
    )
    thinking_text: Optional[str] = Field(
        default=None,
        description=(
            "Provider reasoning for this assistant turn, when stored. "
            "Used by chat UIs after reload; not model replay content."
        ),
        json_schema_extra={"example": "I should look up the current price first."},
    )
    thinking_ms: Optional[int] = Field(
        default=None,
        description=(
            "How long the agent thought this turn, in milliseconds, when it was timed. "
            "Present only with thinking_text; chat UIs title the thinking block with it."
        ),
        json_schema_extra={"example": 4200},
    )
    model_calls: Optional[List[ConversationModelCall]] = Field(
        default=None,
        description=(
            "This assistant turn's model calls as their activity rows read (label, status, "
            "step, duration_ms, model). Used by chat UIs after reload to show the same steps as live."
        ),
    )
    tool_summaries: Optional[List[ConversationToolSummary]] = Field(
        default=None,
        description=(
            "Short tool name, status, and preview for this assistant turn. "
            "Optional step is the loop iteration for sidebar Step N. "
            "Used by chat UIs after reload; not full tool payloads."
        ),
    )
    media: Optional[List[ConversationHistoryMedia]] = Field(
        default=None,
        description=(
            "Artifact-backed images produced this assistant turn. "
            "Same list the live end event carries. Used by chat UIs after "
            "reload; not next-turn model content."
        ),
    )
    citations: Optional[List[TurnCitation]] = Field(
        default=None,
        description=(
            "Sources this assistant turn's tools showed the model (places in the person's files, and links "
            "from web search, bundle tools and MCP tools), "
            "``cited`` where the reply names them. Same list the live end event carries. "
            "Used by chat UIs after reload; not next-turn model content."
        ),
    )
    cost_usd: Optional[float] = Field(
        default=None,
        description=(
            "Estimated USD for this agent's priced model calls. "
            "Omitted when unpriced; never means free."
        ),
        json_schema_extra={"example": 0.0124},
    )
    history_sent: Optional[ConversationHistorySent] = Field(
        default=None,
        description=(
            "How much of the conversation this agent's model was sent on this turn: the history's tokens, "
            "the history size and the limit that set it, turns sent and left out, prompt and cached tokens. "
            "Same record the live end event carries. Used by chat UIs after reload; not model replay content."
        ),
    )
    inbox: Optional[ConversationInboxMark] = Field(
        default=None,
        description=(
            "Set on a user message that was sent while a turn was running: who sent it, and whether the "
            "agent answered it. The message belongs to that turn and stands where the agent read it."
        ),
    )
    stopped: Optional[bool] = Field(
        default=None,
        description=(
            "True on an assistant reply the person stopped: the text is what had streamed when they "
            "pressed Stop, and the tool summaries are the calls that had finished. Omitted otherwise."
        ),
        json_schema_extra={"example": True},
    )
    spawn_children: Optional[List[ConversationSpawnChild]] = Field(
        default=None,
        description=(
            "Card pointers to isolated spawn-child conversations created during "
            "this assistant turn. Each card includes the child's thinking, tool "
            "summaries, and cost when those were stored on the child conversation. "
            "Used by chat UIs after reload; not model replay content."
        ),
    )


def _coerce_conversation_history(raw: Any) -> List[ConversationHistoryMessage]:
    """Map command payload dicts to typed history items for OpenAPI and validation."""
    if not isinstance(raw, list):
        return []
    out: List[ConversationHistoryMessage] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            out.append(ConversationHistoryMessage.model_validate(item))
        except Exception as e:
            logger.debug(
                "conversation_history_item_coerce_failed",
                error=str(e),
                keys=list(item.keys()),
            )
    return out


def _conversation_priced_cost(tenant_id: Optional[str], conversation_id: str) -> Optional[float]:
    """Priced conversation rollup, or None when unknown (not free)."""
    cid = (conversation_id or "").strip()
    if not cid or not tenant_id:
        return None
    try:
        from motet.core.conversations.transcript_storage import coerce_cost_usd
        from motet.core.cost import get_cost_tracking_service

        summary = get_cost_tracking_service().get_conversation_cost_summary(
            tenant_id,
            cid,
            include_children=True,
        )
        if int(summary.get("priced_event_count") or 0) <= 0:
            return None  # no call, or none with a price: unknown, not free
        return coerce_cost_usd(summary.get("cost_usd"))
    except Exception as e:
        logger.debug(
            "conversation_priced_cost_unavailable",
            conversation_id=cid,
            error=str(e),
            error_type=type(e).__name__,
        )
        return None


class ConversationSummarySentence(BaseModel):
    """One sentence of a conversation's summary, with the facts it states."""

    text: str = Field(..., description="The sentence, written to the person",
                      json_schema_extra={"example": "You chose the blue sailboat for its lower running costs."})
    fact_ids: List[str] = Field(default_factory=list, description="Ids of the person's facts the sentence states",
                                json_schema_extra={"example": ["8f0c2a4e-1d5b-4c3a-9e7f-2b6d1a0c9e11"]})


class ConversationSummary(BaseModel):
    """The conversation's summary, written once it went quiet and refreshed after enough new turns."""

    text: str = Field(..., description="The summary's sentences joined",
                      json_schema_extra={"example": "You chose the blue sailboat for its lower running costs."})
    sentences: List[ConversationSummarySentence] = Field(default_factory=list, description="The summary, sentence by sentence")
    summarized_at: Optional[str] = Field(None, description="The time of the newest turn the summary covers (ISO 8601, UTC)",
                                         json_schema_extra={"example": "2026-10-12T18:40:00+00:00"})


class QueuedConversationMessage(BaseModel):
    """A message that waits for a turn of its own."""

    message_id: str = Field(..., description="The message's id", json_schema_extra={"example": "msg_7f3a"})
    text: str = Field(..., description="What it says", json_schema_extra={"example": "Then write the release note"})
    attachments: List[ConversationHistoryAttachment] = Field(default_factory=list, description="Files sent with it")
    sent_at: float = Field(..., description="When it was sent, in Unix seconds",
                           json_schema_extra={"example": 1798761600.0})
    place: int = Field(..., description="Its place in the queue, from 1", json_schema_extra={"example": 1})


class ConversationQueue(BaseModel):
    """A conversation's queued messages."""

    held: Optional[Literal["stopped", "failed", "limit", "auth_required", "expired", "refused"]] = Field(
        None,
        description=(
            "Why the queue waits for the person, or null when it runs on its own after the current turn. The last "
            "turn was `stopped`, `failed`, reached a `limit`, needed a sign-in (`auth_required`) or its approval "
            "`expired`; or the next message's turn was `refused` (access or spend). Sending a queued message lets "
            "the rest go on."
        ),
        json_schema_extra={"example": "stopped"},
    )
    messages: List[QueuedConversationMessage] = Field(default_factory=list, description="In the order they run")


class QueuedMessageEdit(BaseModel):
    """What a queued message should say."""

    text: str = Field(..., min_length=1, description="The new text; its files and settings stay",
                      json_schema_extra={"example": "Then write the release note, in German"})


class QueuedMessageSent(BaseModel):
    """What became of a queued message that was sent now."""

    message_id: str = Field(..., description="The message's id", json_schema_extra={"example": "msg_7f3a"})
    outcome: Literal["started", "joined", "held"] = Field(
        ...,
        description=(
            "`started`: it runs as a turn of its own. `joined`: it joined the running turn, whose stream carries a "
            "`steered` frame. `held`: its turn may not start, and it waits in the queue"
        ),
        json_schema_extra={"example": "started"},
    )
    task_id: Optional[str] = Field(
        None,
        description="The turn to follow at /api/v1/tasks/{task_id}/events; null while the running turn stores its "
                    "reply (its `end` frame names the next one)",
        json_schema_extra={"example": "task-xyz789"},
    )


class ConversationDetailResponse(ConversationParentage):
    """Response model for conversation details."""
    conversation_id: str = Field(..., description="Conversation ID", json_schema_extra={"example": "conv-123"})
    history: List[ConversationHistoryMessage] = Field(
        ...,
        description=(
            "A page of the conversation's history, oldest message first: the newest page_size turns, or with "
            "cursor the turns before that page; entries may include agent_id"
        ),
    )
    next_cursor: Optional[str] = Field(
        None,
        description="Pass as cursor for the page of turns before this one; null when this page starts the conversation",
        json_schema_extra={"example": "151"},
    )
    counts: Dict[str, int] = Field(
        ...,
        description="Memory and vector counts",
        json_schema_extra={"example": {"memory": 10, "vector": 5}},
    )
    summary: Optional[ConversationSummary] = Field(
        None,
        description=(
            "The conversation's summary, or null before it has gone quiet, when it has fewer than two exchanges "
            "that are not greetings or thanks, with summaries off by memory policy, "
            "or when the person marked it \"don't remember this chat\""
        ),
    )
    cost_usd: Optional[float] = Field(
        None,
        description=(
            "Estimated USD for this conversation when priced model calls were recorded. "
            "Includes workflow conversation_scope and spawn children. Omitted when unknown."
        ),
        json_schema_extra={"example": 0.0412},
    )
    turn_agent_id: Optional[str] = Field(
        None,
        description=(
            "Agent that runs follow-up turns when it differs from the list-scope "
            "agent (e.g. core.subagent on a spawn child)."
        ),
        json_schema_extra={"example": "core.subagent"},
    )
    queue: ConversationQueue = Field(
        default_factory=lambda: ConversationQueue(held=None),
        description="The caller's messages that wait for a turn of their own, in the order they run",
    )
    started_from: Optional[ConversationStartedFrom] = Field(
        None, description="The conversation this one was started from, or null",
    )
    started: List[ConversationStartedChat] = Field(
        default_factory=list, description="The new chats this conversation's cards created",
    )


class ConversationClearResponse(BaseModel):
    """Response model for conversation clear operation."""
    conversation_id: str = Field(..., description="Cleared conversation ID", json_schema_extra={"example": "conv-123"})
    cleared: Dict[str, int] = Field(
        ...,
        description=(
            "Counts of cleared items across this conversation and isolated descendants: memory, vector, artifacts "
            "(the turns' stored tool data, and the files the chats made with delete_files) and workspaces "
            "(discarded with their files)"
        ),
        json_schema_extra={"example": {"memory": 10, "vector": 5, "artifacts": 2, "workspaces": 1}},
    )
    child_conversation_ids: List[str] = Field(
        default_factory=list,
        description=(
            "Isolated descendant conversation ids cleared with this conversation "
            "(spawn children and workflow conversation_scope children)."
        ),
        json_schema_extra={"example": ["iso-ab12cd34ef56"]},
    )


def _clear_response(conversation_id: str, data: Dict[str, Any]) -> ConversationClearResponse:
    kids = data.get("child_conversation_ids") or []
    if not isinstance(kids, list):
        kids = []
    return ConversationClearResponse(
        conversation_id=data.get("conversation_id", conversation_id),
        cleared=data.get("cleared") or {"memory": 0, "vector": 0},
        child_conversation_ids=[str(item) for item in kids if item],
    )


class ConversationRenameRequest(BaseModel):
    """Request body for renaming a conversation."""
    title: str = Field(..., description="New display title", json_schema_extra={"example": "My Chat"}, min_length=1)


class ConversationRenameResponse(BaseModel):
    """Response model for conversation rename operation."""
    conversation_id: str = Field(..., description="Conversation ID", json_schema_extra={"example": "conv-123"})
    title: str = Field(..., description="Updated display title", json_schema_extra={"example": "My Chat"})


@router.get(
    "",
    summary="List conversations",
    description="Get list of conversations for the current principal in the tenant",
    response_model=ConversationListResponse,
    response_description="List of conversations with id, title, timestamps, and optional scope/parent fields",
    responses={
        200: {"description": "Conversation list returned"},
        400: {"description": "Invalid or unknown surface_id"},
        403: {"description": "Not authorized to list the requested agent"},
        404: {"description": "Unknown agent_id"},
        503: {"description": "Conversation list unavailable; retry after Retry-After seconds"},
        504: {"description": "The list command timed out"},
    },
)
async def list_conversations(
    request: Request,
    principal: Principal = Depends(get_current_principal),
    agent_id: Optional[str] = Query(None, description="Filter by agent (e.g. core.default). Omitted defaults to core.default."),
    surface_id: Optional[str] = Query(None, description="Filter by surface (e.g. demo_chat, ops_dashboard). Omitted returns all surfaces for agent."),
):
    """
    List all conversations for the principal in the tenant.
    Optional agent_id and surface_id filter; response includes scope fields when present.
    When the list cannot be read the answer is 503 with a reason, never an empty list.
    """
    from motet.core.commands.builtin.conversation import conversations_list as conversations_list_cmd
    from motet.core.commands.command_data_classes import ListConversationsData

    qualified_agent_id, validated_surface_id = await asyncio.to_thread(
        _enforce_list_scope, agent_id, surface_id, principal
    )
    project_id, tenant_id, principal_id = get_principal_context(principal)
    command = _distributed_command(
        conversations_list_cmd,
        task_id=str(uuid4()),
        conversation_id="",
        data=ListConversationsData(
            limit=100,
            agent_id=qualified_agent_id,
            surface_id=validated_surface_id,
        ),
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
    )
    data = await _run_conversation_command(command, operation="list_conversations")
    raw = data.get("conversations") or []
    return ConversationListResponse(conversations=[_conversation_item_from_row(c) for c in raw])


CONVERSATION_VIEW_ACTION = "api.conversation_view"
CONVERSATION_EXPORT_ACTION = "api.conversation_export"
CONVERSATION_DELETE_ACTION = "api.conversation_delete"
#: The most conversations the admin listing returns, newest first.
PEOPLE_CONVERSATIONS_LIMIT = 1000


class PeopleConversation(BaseModel):
    """One conversation as an admin sees it: whose, which agent, when; never its title or what was said."""

    conversation_id: str = Field(..., description="Conversation id", json_schema_extra={"example": "conv-123"})
    owner_id: str = Field(..., description="Whose conversation it is", json_schema_extra={"example": "u-123"})
    agent_id: Optional[str] = Field(None, description="The agent", json_schema_extra={"example": "core.default"})
    surface_id: Optional[str] = Field(None, description="Where it was held", json_schema_extra={"example": "demo_chat"})
    created_at: Optional[float] = Field(None, description="When it started (Unix seconds)")
    updated_at: Optional[float] = Field(None, description="Its last activity (Unix seconds)")
    parent_conversation_id: Optional[str] = Field(None, description="The parent, for a spawned conversation")
    owned: bool = Field(default=False, description="Whether it is the caller's own")


class PersonConversationTotals(BaseModel):
    """One person's conversations in the project, counted."""

    owner_id: str = Field(..., description="Whose", json_schema_extra={"example": "u-123"})
    conversations: int = Field(..., description="How many", json_schema_extra={"example": 14})
    last_activity: Optional[float] = Field(default=None, description="The newest's last activity (Unix seconds)")


class PeopleConversationsResponse(BaseModel):
    """Every person's conversations in the project for an admin, or per-person totals when the setting is off."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="The project", json_schema_extra={"example": "default"})
    mode: Literal["conversations", "totals"] = Field(..., description="conversations under with_reason; totals under off")
    admin_data_access: str = Field(..., description="The organization's setting", json_schema_extra={"example": "with_reason"})
    conversations: List[PeopleConversation] = Field(default_factory=list, description="Newest first (mode conversations)")
    totals: List[PersonConversationTotals] = Field(default_factory=list, description="Per person (mode totals)")
    truncated: bool = Field(False, description="Whether the project has more conversations than were returned")
    principals: Dict[str, PrincipalLabel] = Field(
        default_factory=dict, description="Name and email of each owner the directory knows, by id")


def _people_conversations(tenant_id: str, project_id: str, owner_id: Optional[str], caller_id: str) -> Dict[str, Any]:
    from motet.core.conversations.registry import list_project_conversations_sync
    from motet.core.tenancy.admin_data_access import AdminDataAccess
    from motet.core.tenancy.tenant_registry import TenantRegistry

    setting = TenantRegistry().get_tenant(tenant_id).admin_data_access
    off = setting is AdminDataAccess.OFF
    # Totals count every conversation; the listing returns the newest.
    rows, truncated = list_project_conversations_sync(project_id, tenant_id, owner_id=owner_id,
                                                      limit=None if off else PEOPLE_CONVERSATIONS_LIMIT)
    if off:
        totals: Dict[str, PersonConversationTotals] = {}
        for r in rows:
            t = totals.setdefault(r["owner_id"], PersonConversationTotals(owner_id=r["owner_id"], conversations=0))
            t.conversations += 1
            stamp = float(r.get("updated_at") or r.get("created_at") or 0) or None
            if stamp and (t.last_activity is None or stamp > t.last_activity):
                t.last_activity = stamp
        return {"mode": "totals", "admin_data_access": setting.value, "truncated": truncated,
                "totals": sorted(totals.values(), key=lambda t: -t.conversations)}
    conversations = [PeopleConversation(
        conversation_id=str(r["id"]), owner_id=r["owner_id"], agent_id=r.get("agent_id"), surface_id=r.get("surface_id"),
        created_at=float(r["created_at"]) if r.get("created_at") else None,
        updated_at=float(r["updated_at"]) if r.get("updated_at") else None,
        parent_conversation_id=r.get("parent_conversation_id"), owned=r["owner_id"] == caller_id) for r in rows]
    return {"mode": "conversations", "admin_data_access": setting.value, "conversations": conversations,
            "truncated": truncated}


@router.get(
    "/people",
    response_model=PeopleConversationsResponse,
    summary="Every person's conversations in the project, for its admins",
    responses={200: {"description": "The conversations without titles, or per-person totals under off"},
               403: {"description": "Needs an admin of the organization"},
               503: {"description": "The registry could not be read"}},
)
async def list_people_conversations(
    owner_id: Optional[str] = Query(None, description="Only this person's conversations"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> PeopleConversationsResponse:
    """For an admin: every conversation in the project with its owner, agent, start and last activity, newest
    first; never its title (the person's first message) or what was said. Opening one is
    ``POST /{conversation_id}/admin-open`` (a case or a reason, recorded). Under the organization's ``off``
    setting, per-person totals only."""
    from ..shared.principals import resolve_principals

    tenant_id, project_id = admin_project_scope(principal, scope)
    try:
        listed = await asyncio.to_thread(_people_conversations, tenant_id, project_id, owner_id, principal.id)
    except Exception as exc:
        logger.error("people_conversations_unavailable", tenant_id=tenant_id, project_id=project_id,
                     error=str(exc), error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The conversation list cannot be read right now")
    owners = {c.owner_id for c in listed.get("conversations", [])} | {t.owner_id for t in listed.get("totals", [])}
    names = await resolve_principals([tenant_id], owners)
    return PeopleConversationsResponse(**listed, tenant_id=tenant_id, project_id=project_id, principals=names)


@router.get(
    "/{conversation_id}",
    summary="Get conversation details",
    description=(
        'Get conversation history and counts for a specific conversation. Each history message may include **agent_id** (qualified registry id) for the authoring agent, **parent_agent_id** when the author is a nested loop, **thinking_text** when provider reasoning was stored (with **thinking_ms**, how long the agent thought, when it was timed), **model_calls** (each model call of the turn: label, status, step, duration, model), **tool_summaries** (name, status, preview) when tools ran, **media** (artifact-backed images from this turn), **citations** (sources the tools of this turn showed the model: places in files, and links from web search, bundle tools and MCP tools; cited where the reply names them), **cost_usd** when that agent loop recorded a priced estimate, **history_sent** (how much of the conversation the model was sent), and **spawn_children** when this turn created isolated spawn conversations. The conversation may include **summary** (its sentences and when it was written; null until it has gone quiet), **cost_usd** for the priced conversation rollup, **turn_agent_id** when follow-up uses a different agent than the list scope, and **parent_conversation_id** (null for root chats). An id that was never created is 404 with code conversation_not_found.'
    ),
    response_model=ConversationDetailResponse,
    response_description="Conversation details with typed history messages and counts",
    responses={200: {"description": "Conversation returned"}, **_ERROR_RESPONSES},
)
async def get_conversation(
    request: Request,
    conversation_id: str,
    cursor: Optional[str] = Query(None, description="The next_cursor of the page read before; omit for the newest page",
                                  json_schema_extra={"example": "151"}),
    page_size: int = Query(DEFAULT_PAGE_TURNS, ge=1, le=MAX_PAGE_TURNS, description="Turns on the page (1 to 200)"),
    principal: Principal = Depends(get_current_principal),
):
    """
    Get conversation details: history and counts via conversation_get command.
    Auth: same as chat (JWT, X-API-Key, or service account).
    An id that was never created is 404 (``conversation_not_found``); when
    the history cannot be read the answer is 503 with a reason.

    History items are typed in OpenAPI: each message may include **agent_id** when the canonical
    transcript recorded the authoring agent, **parent_agent_id** when the author
    is a nested loop, **thinking_text** when provider reasoning was stored
    (with **thinking_ms** when it was timed), **model_calls** (the turn's
    model calls as their activity rows read),
    **tool_summaries** (name, status, preview) when tools ran, **media**
    (artifact-backed images from this turn), **citations** (sources the
    turn's tools showed the model: file places and links), and
    **spawn_children** when this turn created isolated spawn conversations,
    **inbox** on a message sent while a turn was running,
    and **stopped** on a reply the person stopped (its text is what had
    streamed). The conversation includes **parent_conversation_id** (null for root chats).
    The history is one page: the newest ``page_size`` turns (50 unless set),
    or with ``cursor`` the turns before the page that returned it;
    ``next_cursor`` reads the page before, null at the conversation's start.
    A cursor no page returned is 422.
    """
    project_id, tenant_id, principal_id = get_principal_context(principal)
    try:
        parse_page_cursor(cursor)
    except ValueError:
        raise HTTPException(status_code=422, detail="cursor is not a next_cursor this endpoint returned")
    detail = await _conversation_detail(conversation_id, project_id=project_id, tenant_id=tenant_id,
                                        principal_id=principal_id, operation="get_conversation",
                                        cursor=cursor, page_size=page_size)
    # Read once the command has answered: it has checked that the conversation is the caller's.
    detail.queue = await asyncio.to_thread(_queue_of, tenant_id, conversation_id)
    await asyncio.to_thread(_name_askers, detail, project_id, tenant_id, principal_id)
    return detail


def _name_askers(detail: Any, project_id: str, tenant_id: str, principal_id: str) -> None:
    """Title each chat that asked this one as it is titled now; it may have had none when it asked."""
    from ....core.conversations.registry import get_conversation_sync

    titles: Dict[str, str] = {}
    for message in detail.history:
        mark = message.inbox
        if mark is None or not mark.from_conversation_id:
            continue
        asker = mark.from_conversation_id
        if asker not in titles:
            row = get_conversation_sync(project_id, tenant_id, principal_id, asker)
            titles[asker] = str((row or {}).get("title") or "")
        mark.from_title = titles[asker] or mark.from_title


def _queue_of(tenant_id: str, conversation_id: str) -> ConversationQueue:
    from ....core.conversations.inbox import ConversationInbox

    found = ConversationInbox(tenant_id, conversation_id).queue()
    return ConversationQueue.model_validate({
        "held": found.held or None,
        "messages": [{**entry, "attachments": entry.get("attachments") or [], "place": place}
                     for place, entry in enumerate(found.entries, start=1)],
    })


async def _queue_owner(conversation_id: str, principal: Principal) -> Owner:
    """Who acts on the conversation's queue; 403 when the conversation is another person's."""
    project_id, tenant_id, principal_id = get_principal_context(principal)
    try:
        await asyncio.to_thread(require_not_owned_by_other_sync, project_id=project_id, tenant_id=tenant_id,
                                principal_id=principal_id, conversation_id=conversation_id)
    except ConversationAccessDenied as exc:
        raise PublicHTTPException(public_error(PublicErrorCode.ACCESS_DENIED)) from exc
    return Owner(tenant_id, project_id, principal_id)


_QUEUE_RESPONSES: Dict[Any, Dict[str, Any]] = {
    403: _ERROR_RESPONSES[403],
    409: {"description": "The message is no longer queued: its turn has started, or it was deleted "
                         "(code not_queued)"},
}


@router.put(
    "/{conversation_id}/queue/{message_id}",
    summary="Change a queued message",
    response_model=ConversationQueue,
    response_description="The conversation's queue",
    responses={200: {"description": "Message changed"}, **_QUEUE_RESPONSES},
)
async def edit_queued_message(
    conversation_id: str,
    message_id: str,
    body: QueuedMessageEdit,
    principal: Principal = Depends(get_current_principal),
):
    """Change what a message says while it waits for its turn; its files, settings and place stay."""
    owner = await _queue_owner(conversation_id, principal)
    await asyncio.to_thread(edit_queued, owner, conversation_id, message_id, body.text)
    return await asyncio.to_thread(_queue_of, owner.tenant_id, conversation_id)


@router.delete(
    "/{conversation_id}/queue/{message_id}",
    summary="Delete a queued message",
    response_model=ConversationQueue,
    response_description="The conversation's queue",
    responses={200: {"description": "Message deleted"}, **_QUEUE_RESPONSES},
)
async def delete_queued_message(
    conversation_id: str,
    message_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """Take a message off the queue before its turn starts."""
    owner = await _queue_owner(conversation_id, principal)
    await asyncio.to_thread(delete_queued, owner, conversation_id, message_id)
    return await asyncio.to_thread(_queue_of, owner.tenant_id, conversation_id)


@router.post(
    "/{conversation_id}/queue/{message_id}/send",
    summary="Send a queued message now",
    response_model=QueuedMessageSent,
    response_description="What became of the message",
    responses={
        200: {"description": "Message sent, or held when its turn may not start"},
        403: _ERROR_RESPONSES[403],
        409: {"description": "The message is no longer queued (code not_queued), or it asks for a turn the running "
                             "one cannot become (code turn_running)"},
    },
)
async def send_queued_message(
    conversation_id: str,
    message_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """
    Send a queued message without waiting for its place. With a turn running it joins that turn; otherwise it
    starts one. A held queue goes on after it.
    """
    owner = await _queue_owner(conversation_id, principal)
    sent = await asyncio.to_thread(send_queued, owner, conversation_id, message_id)
    outcome: Literal["started", "joined", "held"] = (
        "started" if sent.outcome == "started" else "joined" if sent.outcome == "joined" else "held")
    return QueuedMessageSent(message_id=message_id, task_id=sent.task_id or None, outcome=outcome)


async def _conversation_detail(conversation_id: str, *, project_id: str, tenant_id: str, principal_id: str,
                               operation: str, cursor: Optional[str] = None,
                               page_size: int = DEFAULT_PAGE_TURNS) -> "ConversationDetailResponse":
    """A page of the conversation's history and its counts, read by ``conversation_get`` as ``principal_id``."""
    from motet.core.commands.builtin.conversation import conversation_get as conversation_get_cmd
    from motet.core.commands.command_data_classes import GetConversationData

    command = _distributed_command(
        conversation_get_cmd,
        task_id=str(uuid4()),
        conversation_id=conversation_id,
        data=GetConversationData(conversation_id=conversation_id, cursor=cursor, page_size=page_size),
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
    )
    data = await _run_conversation_command(command, operation=operation, conversation_id=conversation_id)
    if data.get("found") is False:
        raise PublicHTTPException(public_error(PublicErrorCode.CONVERSATION_NOT_FOUND))
    return ConversationDetailResponse(
        conversation_id=data.get("conversation_id", conversation_id),
        history=_coerce_conversation_history(data.get("history")),
        next_cursor=data.get("next_cursor"),
        counts=data.get("counts") or {"memory": 0, "vector": 0},
        summary=data.get("summary"),
        cost_usd=_conversation_priced_cost(tenant_id, conversation_id),
        turn_agent_id=data.get("turn_agent_id"),
        parent_conversation_id=data.get("parent_conversation_id"),
        started_from=data.get("started_from"),
        started=data.get("started") or [],
    )


#: The query option that also deletes the files the chats made.
DELETE_FILES_QUERY = Query(False, description="Also delete the files the chats made (screenshots, generated images, "
                                              "files tools wrote); without it they stay with the person's files")


async def _clear(conversation_id: str, principal: Principal, *, operation: str,
                 delete_files: bool = False) -> ConversationClearResponse:
    project_id, tenant_id, principal_id = get_principal_context(principal)
    return await _clear_as(conversation_id, project_id=project_id, tenant_id=tenant_id, principal_id=principal_id,
                           operation=operation, delete_files=delete_files)


async def _clear_as(conversation_id: str, *, project_id: str, tenant_id: str, principal_id: str,
                    operation: str, delete_files: bool = False) -> ConversationClearResponse:
    """Clear the conversation (registry, memories, vectors, isolated descendants) as ``principal_id``, its owner;
    with ``delete_files``, the files the chats made too."""
    from motet.core.commands.builtin.conversation import conversation_clear as conversation_clear_cmd
    from motet.core.commands.command_data_classes import ClearConversationData

    command = _distributed_command(
        conversation_clear_cmd,
        task_id=str(uuid4()),
        conversation_id=conversation_id,
        data=ClearConversationData(conversation_id=conversation_id, delete_files=delete_files),
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
    )
    data = await _run_conversation_command(command, operation=operation, conversation_id=conversation_id)
    return _clear_response(conversation_id, data)


@router.post(
    "/{conversation_id}/start",
    summary="Create the chat a new-chat card offers",
    description=(
        "The person's click on a card core.start_conversation showed in this conversation. Creates a conversation "
        "with the same project and agent that records this one; a second click answers with the same conversation. "
        "With mode discuss the brief is its first message and nothing runs; with mode do, send the brief to the "
        "returned conversation_id through the chat endpoint"
    ),
    response_model=ConversationStartResponse,
    response_description="The new conversation",
    responses={
        200: {"description": "The conversation, new or already created"},
        409: {"description": "No conversation can be created from this card, with why"},
        **_ERROR_RESPONSES,
    },
)
async def start_conversation_from(
    conversation_id: str,
    body: ConversationStartRequest,
    principal: Principal = Depends(get_current_principal),
):
    """Create the conversation a card offers, or answer with the one it already created."""
    from motet.core.commands.builtin.conversation import conversation_start as conversation_start_cmd
    from motet.core.commands.command_data_classes import StartConversationData

    project_id, tenant_id, principal_id = get_principal_context(principal)
    command = _distributed_command(
        conversation_start_cmd,
        task_id=str(uuid4()),
        conversation_id=conversation_id,
        data=StartConversationData(conversation_id=conversation_id, offer_id=body.offer_id, title=body.title,
                                   brief=body.brief, mode=body.mode),
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
    )
    data = await _run_conversation_command(command, operation="start_conversation_from",
                                           conversation_id=conversation_id)
    if data.get("refused"):
        raise HTTPException(status_code=409, detail=str(data["refused"]))
    return ConversationStartResponse(conversation_id=data["conversation_id"], created=bool(data.get("created")),
                                     agent_id=data.get("agent_id"))


@router.post(
    "/{conversation_id}/clear",
    summary="Clear conversation",
    description=(
        "Clear this conversation and its isolated descendants from the registry and associated memories/vectors "
        "and discard their workspaces. The files the chats made stay unless delete_files is set"
    ),
    response_model=ConversationClearResponse,
    response_description="Clear operation results",
    responses={200: {"description": "Conversation cleared"}, **_ERROR_RESPONSES},
)
async def clear_conversation(
    conversation_id: str,
    delete_files: bool = DELETE_FILES_QUERY,
    principal: Principal = Depends(get_current_principal),
):
    """
    Clear a conversation via conversation_clear (registry + memory/vector, plus isolated descendants).
    Auth: same as chat (JWT, X-API-Key, or service account).
    """
    return await _clear(conversation_id, principal, operation="clear_conversation", delete_files=delete_files)


@router.patch(
    "/{conversation_id}",
    summary="Rename conversation",
    description="Update the display title of a conversation",
    response_model=ConversationRenameResponse,
    response_description="Updated conversation id and title",
    responses={200: {"description": "Conversation renamed"}, **_ERROR_RESPONSES},
)
async def rename_conversation(
    conversation_id: str,
    body: ConversationRenameRequest,
    principal: Principal = Depends(get_current_principal),
):
    """
    Rename a conversation via conversation_rename command.
    Auth: same as chat (JWT, X-API-Key, or service account).
    """
    from motet.core.commands.builtin.conversation import conversation_rename as conversation_rename_cmd
    from motet.core.commands.command_data_classes import UpdateConversationTitleData

    project_id, tenant_id, principal_id = get_principal_context(principal)
    command = _distributed_command(
        conversation_rename_cmd,
        task_id=str(uuid4()),
        conversation_id=conversation_id,
        data=UpdateConversationTitleData(conversation_id=conversation_id, title=body.title.strip()),
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
    )
    data = await _run_conversation_command(command, operation="rename_conversation", conversation_id=conversation_id)
    return ConversationRenameResponse(
        conversation_id=data.get("conversation_id", conversation_id),
        title=data.get("title", body.title.strip()),
    )


@router.delete(
    "/{conversation_id}",
    summary="Delete conversation",
    description=(
        "Remove this conversation and its isolated descendants from the registry, clear associated memories/vectors "
        "and discard their workspaces with every file in them. The files the chats made (screenshots, generated "
        "images, files tools wrote) stay with the person's files unless delete_files is set"
    ),
    response_model=ConversationClearResponse,
    response_description="Deleted conversation id and cleared counts",
    responses={200: {"description": "Conversation deleted"}, **_ERROR_RESPONSES},
)
async def delete_conversation(
    conversation_id: str,
    delete_files: bool = DELETE_FILES_QUERY,
    principal: Principal = Depends(get_current_principal),
):
    """
    Delete a conversation (same as clear) via conversation_clear, including isolated descendants: registry,
    memory/vector and their workspaces (seat and volume); with delete_files, the files the chats made.
    Auth: same as chat (JWT, X-API-Key, or service account).
    """
    return await _clear(conversation_id, principal, operation="delete_conversation", delete_files=delete_files)


class AdminConversationRequest(BaseModel):
    """An admin's open, export or delete of a person's conversation: a reason, unless an open case covers them."""

    reason: Optional[str] = Field(default=None, max_length=500, description="Why (5 to 500 characters); not "
                                  "needed inside an open case that covers the person",
                                  json_schema_extra={"example": "HR ticket 88: the hand-over discussion"})


class AdminConversationResponse(BaseModel):
    """A person's conversation an admin opened or exported: its owner, title and transcript, read only."""

    owner_id: str = Field(..., description="Whose conversation it is", json_schema_extra={"example": "u-123"})
    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="The project", json_schema_extra={"example": "default"})
    title: Optional[str] = Field(None, description="Its title (the person's first message)")
    basis: str = Field(..., description="What allowed the read: owner, case or reason", json_schema_extra={"example": "case"})
    conversation: ConversationDetailResponse = Field(..., description="The whole transcript as its owner sees it "
                                                     "(every page; next_cursor is null)")
    exported_at: Optional[datetime] = Field(default=None, description="When it was exported (an export only)")


async def _admin_read(conversation_id: str, principal: Principal, scope: ManageAppScope, reason: Optional[str],
                      action: str) -> tuple[str, str, str, str]:
    """(tenant, project, owner, basis) for an admin's action on a conversation, its access row written."""
    from motet.core.conversations.ownership import get_conversation_owner_sync
    from motet.core.privacy.access import Item, ItemKind
    from ..shared.content_access import authorize_content_read

    tenant_id, project_id = admin_project_scope(principal, scope)
    owner = await asyncio.to_thread(get_conversation_owner_sync, project_id, tenant_id, conversation_id)
    if not owner:
        raise PublicHTTPException(public_error(PublicErrorCode.CONVERSATION_NOT_FOUND))
    item = Item(ItemKind.CONVERSATION, conversation_id, owner_id=owner, tenant_id=tenant_id, project_id=project_id)
    access = await authorize_content_read(principal, item, action=action, project_id=project_id, reason=reason)
    return tenant_id, project_id, owner, access.basis.value


async def _admin_conversation(conversation_id: str, principal: Principal, scope: ManageAppScope,
                              reason: Optional[str], action: str) -> AdminConversationResponse:
    from motet.core.conversations.registry import get_conversation_sync

    tenant_id, project_id, owner, basis = await _admin_read(conversation_id, principal, scope, reason, action)
    # The read runs as the owner, the only principal the transcript opens for; the access row names the admin.
    # An admin opens or exports the whole transcript: every page, oldest page first in the history.
    detail = await _conversation_detail(conversation_id, project_id=project_id, tenant_id=tenant_id,
                                        principal_id=owner, operation=action, page_size=MAX_PAGE_TURNS)
    while detail.next_cursor:
        older = await _conversation_detail(conversation_id, project_id=project_id, tenant_id=tenant_id,
                                           principal_id=owner, operation=action, cursor=detail.next_cursor,
                                           page_size=MAX_PAGE_TURNS)
        detail = detail.model_copy(update={"history": older.history + detail.history,
                                           "next_cursor": older.next_cursor})
    row = await asyncio.to_thread(get_conversation_sync, project_id, tenant_id, owner, conversation_id) or {}
    return AdminConversationResponse(owner_id=owner, tenant_id=tenant_id, project_id=project_id, title=row.get("title"),
                                     basis=basis, conversation=detail)


_ADMIN_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    403: {"description": "Needs an admin; or a case or a reason (reason_needed); or the setting is off (admin_access_off)"},
    404: {"description": "No such conversation in the project"},
    503: {"description": "The Audit row could not be written or the transcript read; nothing was read"},
}


@router.post("/{conversation_id}/admin-open", response_model=AdminConversationResponse,
             summary="Open a person's conversation (admins: a case or a reason, recorded)",
             responses={200: {"description": "The transcript, read only"}, **_ADMIN_RESPONSES})
async def admin_open_conversation(
    conversation_id: str,
    body: AdminConversationRequest = Body(default_factory=AdminConversationRequest),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> AdminConversationResponse:
    """Read a person's conversation with its title, inside an open case that covers them or with a reason, while
    the organization's admin data access is with_reason. Writes an access row (``api.conversation_view``) first."""
    return await _admin_conversation(conversation_id, principal, scope, body.reason, CONVERSATION_VIEW_ACTION)


@router.post("/{conversation_id}/admin-export", response_model=AdminConversationResponse,
             summary="Export a person's conversation (admins: a case or a reason, recorded)",
             responses={200: {"description": "The transcript as a file's content"}, **_ADMIN_RESPONSES})
async def admin_export_conversation(
    conversation_id: str,
    body: AdminConversationRequest = Body(default_factory=AdminConversationRequest),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> AdminConversationResponse:
    """The same as an open, recorded as an export (``api.conversation_export``), with the export's time."""
    exported = await _admin_conversation(conversation_id, principal, scope, body.reason, CONVERSATION_EXPORT_ACTION)
    return exported.model_copy(update={"exported_at": datetime.now(timezone.utc)})


@router.post("/{conversation_id}/admin-delete", response_model=ConversationClearResponse,
             summary="Delete a person's conversation (admins: a case or a reason, recorded)",
             responses={200: {"description": "Deleted"}, **_ADMIN_RESPONSES})
async def admin_delete_conversation(
    conversation_id: str,
    delete_files: bool = DELETE_FILES_QUERY,
    body: AdminConversationRequest = Body(default_factory=AdminConversationRequest),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> ConversationClearResponse:
    """Delete a person's conversation and its isolated descendants under the same rule as an open
    (``api.conversation_delete`` written first)."""
    tenant_id, project_id, owner, _basis = await _admin_read(conversation_id, principal, scope, body.reason,
                                                             CONVERSATION_DELETE_ACTION)
    return await _clear_as(conversation_id, project_id=project_id, tenant_id=tenant_id, principal_id=owner,
                           operation=CONVERSATION_DELETE_ACTION, delete_files=delete_files)
