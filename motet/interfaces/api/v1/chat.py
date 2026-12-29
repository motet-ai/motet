"""
Motet - Chat API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The chat API: ``POST /api/v1/chat`` (JSON, or Server-Sent Events with
    ``stream: true``) and ``WS /api/v1/chat/ws``, which run the same turns.
    Both authenticate the same way, prepare a turn with ``_prepare_turn`` and
    send the frames ``_turn_frames`` yields: ``task_created`` (the turn's
    task id) first, then the turn's frames to ``end`` or ``suspended``. A
    turn whose client leaves runs on; Stop is
    ``POST /api/v1/tasks/{task_id}/cancel``.

Dependencies:
    - fastapi: routes, WebSocket, StreamingResponse
    - motet.core: MotetStack and its orchestrator (stream_events)
    - motet.core.commands.public_errors: the error contract for refusals and frames

Usage:
    from motet.interfaces.api.v1.chat import router

    app.include_router(router)

Notes:
    - ``_prepare_turn`` refuses another principal's conversation before any
      stack is built, applies Continue (``continue_after_budget``), resolves
      the agent for the caller's organization (``agent_for_tenant``: a core
      agent or one of a bundle the organization has installed, by qualified
      id or alias; ``agent_not_found`` otherwise), stamps the caller's
      verified roles (``X-Role`` only selects a held role), validates the
      surface against the agent's own surface list (when the organization's
      agents cannot be read, a turn with a surface answers ``unavailable``
      and a turn without one goes on for the worker to decide), and
      carries ``prefilled_tool_calls``, the caller's ``context`` keys
      (``REQUEST_CONTEXT_KEYS``; any other key is dropped and logged) and
      ``overrides`` (model choice, ``temperature`` and the turn limits, which
      must be positive and only lower the agent's) into the turn's context.
      Refusals are
      ``PublicErrorException``: an HTTP status on POST, an ``error`` frame on
      the WebSocket (which stays open).
    - Each WebSocket message is a POST body; the socket always streams. The
      handshake authenticates with ``principal_for_connection``.
    - ``_client_frame`` (``shared.client_frames.client_frame``, which the
      task stream route uses too) builds every client frame from an
      orchestrator event; each frame carries its task stream entry id (SSE
      ``id:``, WebSocket ``id``), so a client can reattach to the turn
      through ``GET /api/v1/tasks/{task_id}/events`` with ``Last-Event-ID``;
      SSE writes it as ``event: <name>`` / ``data: <json>``, the WebSocket as
      ``{"event": <name>, "data": <json>}``, so both send the same frames and
      fields. Event JSON may include ``agent_id`` (qualified registry id, e.g.
      ``core.default``); nested loops also carry ``parent_agent_id``.
    - Client frames carry no internal ids (``tenant_id``, ``project_id``,
      ``command_id``) and no exception text. A tool or workflow-step failure
      frame has ``code``, a fixed ``error`` message, ``retryable`` and
      ``error_ref``, which finds the full error in the logs.
    - ``usage`` is the running loop token envelope after each model call, with
      top-level ``cost_usd`` when priced (unknown if absent).
    - Inbound messages may include optional per-message ``agent_id`` so Motet-aware
      clients can round-trip transcript provenance into prepare_context merge (issue #138)
    - Errors follow the public error contract (``api/shared/errors.py``). An
      unknown agent is 404 before any stream starts. A failure during a
      stream is an SSE ``error`` frame: the user-safe message as ``error``,
      ``code``, ``retryable`` and ``retry_after_seconds``; the
      non-streaming path answers with the matching HTTP status and body. A
      failure is never sent as the agent's reply. A stopped turn ends with
      ``end`` and ``stop_reason: "cancelled"``.
"""

import asyncio
import json
from contextlib import aclosing, contextmanager
from typing import List, Literal, Optional, Any, Dict, AsyncGenerator, Iterator, Set, Tuple, Union
from fastapi import APIRouter, HTTPException, Header, Body, Request, Depends, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError
import structlog

from ..shared import (
    apply_principal_to_config,
    attach_principal_to_stack,
    get_current_principal,
)
from ..shared.auth import held_role, principal_for_connection, verified_principal_roles
from ..shared.errors import PublicHTTPException
from ..shared.identity import get_principal_context
from ....core.commands.command_data_classes import TurnOverrides
from ....core.conversations.inbox import Owner
from ....core.conversations.registry import get_conversation_sync
from ....core.orchestration.turn import asks
from ....core.orchestration.stream_entries import public_error_from_event
from ....core.orchestration.turn.turn_context import REQUEST_CONTEXT_KEYS, TURN_OVERRIDE_KEYS
from ....core.conversations.ownership import (
    is_conversation_access_denied,
    require_not_owned_by_other_sync,
)
from ....core.orchestration.turn.budget_continue import (
    CONTINUE_AFTER_BUDGET_USER_MESSAGE,
)
from ....core.commands.public_errors import (
    PublicErrorCode,
    PublicErrorException,
    public_error,
    public_error_for,
)
from ....core.orchestration.orchestrator import turn_error_event
from ....core.types import Principal, Message as CoreMessage

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])


# One frame builder for chat (SSE and WebSocket) and the task stream route.
from ..shared.models import TurnCitation  # noqa: E402
from ..shared.client_frames import client_frame as _client_frame, note_shown, sse_line as _sse_line  # noqa: E402
from ..shared.provider_people import provider_surface, refuse_turn_overrides  # noqa: E402
from ..shared.turn_delivery import Delivery, deliver, free_unstarted, joined_turn_frames  # noqa: E402


async def _ws_send_frame(ws: WebSocket, name: str, body: Dict[str, Any], entry_id: Optional[str] = None) -> None:
    """A WebSocket message: the SSE frame as ``{"event": <name>, "data": <body>}``, with ``id`` when the frame has an entry id."""
    message: Dict[str, Any] = {"event": name, "data": json.loads(json.dumps(body, default=str))}
    if entry_id:
        message["id"] = entry_id
    await ws.send_json(message)


def _chat_agent(raw_id: Optional[str], tenant_id: str) -> Tuple[str, Any, bool]:
    """The agent a chat request names: its qualified id, its config, and whether the organization's agents were read.

    Read and no config is an unknown agent. Not read (its registries did not
    answer): the id as sent and no config, and the caller lets the turn
    decide, which reports an unknown agent as agent_not_found.
    """
    from ....core.agents import agent_for_tenant

    try:
        qualified_id, config = agent_for_tenant(raw_id, tenant_id)
        return qualified_id, config, True
    except Exception as e:
        logger.warning("chat_agent_catalog_unavailable", agent_id=raw_id, tenant_id=tenant_id, error=str(e),
                       error_type=type(e).__name__)
        return (raw_id or "").strip(), None, False


MAX_MENTIONS = 5


class Message(BaseModel):
    """Chat message model.

    Optional ``agent_id`` lets Motet-aware clients round-trip assistant provenance
    from conversation history so prepare_context merge can dedupe
    strictly against stored transcript copies (issue #138).
    """
    role: str = Field(..., description="Message role", json_schema_extra={"example": "user"})
    content: str = Field(..., description="Message content", json_schema_extra={"example": "What is AI?"})
    attachments: Optional[List[Dict[str, Any]]] = Field(None, description="List of UploadAttachment objects")
    agent_id: Optional[str] = Field(
        default=None,
        description=(
            "Optional qualified registry id of the agent that authored this message "
            "(assistant/tool turns). Round-trip from conversation history when available "
            "so transcript merge can match stored provenance."
        ),
        json_schema_extra={"example": "core.default"},
    )
    parent_agent_id: Optional[str] = Field(
        default=None,
        description=(
            "Optional qualified registry id of the agent that started this loop when "
            "the author is nested (for example a spawn child)."
        ),
        json_schema_extra={"example": "core.default"},
    )


def _conversation_rows(principal: Principal, ids: List[str]) -> List[Optional[Dict[str, Any]]]:
    project_id, tenant_id, principal_id = get_principal_context(principal)
    return [get_conversation_sync(project_id, tenant_id, principal_id, cid) for cid in ids]


async def _conversation_agent(principal: Principal, req: "ChatRequest") -> Optional[str]:
    """The agent the request's conversation belongs to; None for a new one. A conversation has one agent, so a
    request that names another is refused."""
    conversation_id = (req.conversation_id or "").strip()
    if not conversation_id:
        return None
    row = (await asyncio.to_thread(_conversation_rows, principal, [conversation_id]))[0]
    bound = [str(a) for a in ((row or {}).get("turn_agent_id"), (row or {}).get("agent_id")) if a]
    if not bound:
        return None
    asked = (req.agent_id or "").strip()
    if not asked:
        return bound[0]
    tenant_id = get_principal_context(principal)[1]
    qualified, config, read = await asyncio.to_thread(_chat_agent, asked, tenant_id)
    if read and config is not None and qualified not in bound:
        raise PublicErrorException(public_error(
            PublicErrorCode.INVALID_REQUEST,
            message=f"This conversation belongs to the agent '{bound[0]}'. Start a new conversation to use "
                    f"'{qualified}'.",
        ))
    return asked


async def _mentioned(principal: Principal, req: "ChatRequest",
                     msgs: List[CoreMessage]) -> Tuple[List[CoreMessage], List[Dict[str, str]]]:
    """The messages with the last user message naming what it mentions, and the turn's ``mentions`` stamp."""
    ids = list(dict.fromkeys(m.conversation_id.strip() for m in req.mentions or []))
    if not ids:
        return msgs, []
    at = next((i for i in range(len(msgs) - 1, -1, -1) if msgs[i].role == "user"), None)
    conversation_id = (req.conversation_id or "").strip()
    if at is None or not conversation_id:
        raise PublicErrorException(public_error(
            PublicErrorCode.INVALID_REQUEST, message="mentions needs a user message and a conversation_id."))
    found = await asyncio.to_thread(_conversation_rows, principal, ids)
    rows = [row for row in found if row is not None]
    if len(rows) != len(ids) or conversation_id in ids:
        raise PublicErrorException(public_error(
            PublicErrorCode.INVALID_REQUEST,
            message="mentions names a conversation that is not another of yours in this project."))
    text = str(msgs[at].content or "")
    named = [{"conversation_id": str(row["id"]), "title": str(row.get("title") or "")} for row in rows]
    noted = msgs[at].model_copy(update={"content": asks.with_mention_note(text, rows)})
    return [*msgs[:at], noted, *msgs[at + 1:]], [{**entry, "text": text} for entry in named]


def _to_core_messages(messages: List[Message]) -> List[CoreMessage]:
    """Map inbound API messages to canonical core Message (preserves agent ids)."""
    out: List[CoreMessage] = []
    for m in messages:
        kwargs: Dict[str, Any] = {
            "role": m.role,
            "content": m.content,
        }
        if m.attachments:
            kwargs["attachments"] = m.attachments
        aid = (m.agent_id or "").strip() if m.agent_id else ""
        if aid:
            kwargs["agent_id"] = aid
        parent = (m.parent_agent_id or "").strip() if m.parent_agent_id else ""
        if parent:
            kwargs["parent_agent_id"] = parent
        out.append(CoreMessage(**kwargs))
    return out


class Mention(BaseModel):
    """A conversation the person names in their message, so the agent may ask it at once."""

    conversation_id: str = Field(
        ..., min_length=1, max_length=200,
        description="Another of the caller's conversations in this project.",
        json_schema_extra={"example": "conv-7f3a"},
    )


class ChatRequest(BaseModel):
    """Request model for chat completion."""
    messages: List[Message] = Field(
        ...,
        description=(
            'List of chat messages. Each message may include optional agent_id (qualified registry id) to round-trip assistant provenance.'
        ),
    )
    stream: bool = Field(default=False, description="Enable streaming response via SSE", json_schema_extra={"example": False})
    overrides: Optional[Dict[str, Any]] = Field(
        None,
        description=(
            "Model choice and limits for this request's turn: model_provider, model_name, model_profile_name, "
            "enable_thinking, reasoning_effort, temperature, and the limits max_cost_usd, max_prompt_tokens and "
            "max_model_calls. A limit must be a positive number and only lowers the agent's own; a higher value "
            "leaves the agent's limit. Other keys are ignored."
        ),
        json_schema_extra={"example": {"model_name": "claude-haiku-5-5", "max_cost_usd": 0.25}},
    )
    conversation_id: Optional[str] = Field(None, description="The conversation the turn joins and is stored in. Without one the turn starts from no history, and it is kept in no conversation or memory", json_schema_extra={"example": "conv-123"})
    context: Optional[Dict[str, Any]] = Field(
        None,
        description=(
            "Per-request turn options: mode (auto, no_tools, agentic), page_context, handback_tools, "
            "handback_tool_names, output_contract and max_tools. Any other key is dropped; model choice and "
            "limits go in overrides."
        ),
        json_schema_extra={"example": {"mode": "no_tools"}},
    )
    agent_id: Optional[str] = Field(
        default=None,
        description="Agent to use (e.g. 'default', 'motet_admin'). Resolved via registry; unknown IDs return 404.",
        json_schema_extra={"example": "default"},
    )
    mentions: Optional[List[Mention]] = Field(
        default=None,
        max_length=MAX_MENTIONS,
        description=(
            "Conversations the last user message mentions (Chat Explorer's @). For this turn the agent may ask "
            "their agents with core.ask_agent without a confirmation, and their agents read the message that "
            "mentioned them. Each must be another of the caller's conversations in this project."
        ),
        json_schema_extra={"example": [{"conversation_id": "conv-7f3a"}]},
    )
    surface_id: Optional[str] = Field(
        default=None,
        description="Surface/channel for conversation scoping; e.g. 'demo_chat', 'ops_dashboard'. Passed to registry on register.",
        json_schema_extra={"example": "demo_chat"},
    )
    prefilled_tool_calls: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = Field(
        default=None,
        description=(
            "Caller-supplied first tool call(s) for a deterministic turn. When set, the agent loop synthesizes and executes these tool call(s) as the turn's first action instead of a planning model call, then continues normally. Each entry is {tool_name, arguments}; multiple entries execute in parallel. A single object is accepted and coerced to a one-element list. Each call passes the checks a call through core.tool_call passes (one of the agent's tools, offered to the person, arguments valid for the tool's schema); any failure fails the turn."
        ),
        json_schema_extra={
            "example": [
                {
                    "tool_name": "workflow_memo.archivist_assessment",
                    "arguments": {"asset_id": "asset-123", "artifact_id": "artifact-456"},
                }
            ]
        },
    )
    continue_after_budget: bool = Field(
        default=False,
        description=(
            "Issue #188: structured Continue after a prior turn stopped with "
            "stop_reason max_iterations or max_model_calls. Starts a **new** agent "
            "turn with a fresh iteration/model-call budget (not a same-budget resume). "
            "When true, ensures the last user message is the typed continue text "
            f"({CONTINUE_AFTER_BUDGET_USER_MESSAGE!r}). Requires conversation_id."
        ),
        json_schema_extra={"example": False},
    )
    if_running: Optional[Literal["interrupt", "refuse", "queue"]] = Field(
        default=None,
        description=(
            "What to do when a turn is already running in the conversation. By default the message joins that "
            "turn: the agent reads it before its next step, and this request is answered with that turn's reply. "
            "`interrupt` stops the running turn, then runs the message as a new one. `refuse` answers 409 "
            "`turn_running` with the running turn's `task_id`. `queue` keeps the message for a turn of its own, "
            "with this request's settings, after the running one, and answers 202 with its `message_id` and place. "
            "With no turn running the message starts one."
        ),
        json_schema_extra={"example": "queue"},
    )


class JoinedTurn(BaseModel):
    """The running turn a message joined."""

    task_id: str = Field(..., description="The turn's task id", json_schema_extra={"example": "task-xyz789"})
    message_id: str = Field(..., description="The message's id in the conversation",
                            json_schema_extra={"example": "msg_7f3a"})
    not_applied: List[str] = Field(
        default_factory=list,
        description="Settings of this request the turn did not take: it had already chosen its model and limits",
        json_schema_extra={"example": ["model_name"]},
    )


class QueuedMessage(BaseModel):
    """The answer to a message that waits for a turn of its own (202)."""

    status: Literal["queued"] = Field(default="queued", description="Always `queued`",
                                      json_schema_extra={"example": "queued"})
    conversation_id: str = Field(..., description="The conversation", json_schema_extra={"example": "conv-123"})
    message_id: str = Field(..., description="The message's id: edit, delete or send it with the conversation's queue "
                                             "routes", json_schema_extra={"example": "msg_7f3a"})
    place: int = Field(..., description="Its place in the queue, from 1", json_schema_extra={"example": 1})
    running_task_id: Optional[str] = Field(
        default=None, description="The turn that runs now; its `end` names the queued turn in `next_task_id`",
        json_schema_extra={"example": "task-xyz789"})


class ChatResponse(BaseModel):
    """Response model for chat completion."""
    content: str = Field(..., description="Chat completion content", json_schema_extra={"example": "AI stands for Artificial Intelligence..."})
    citations: List[TurnCitation] = Field(
        default_factory=list,
        description=(
            "Sources the turn's tools showed the model: places in the person's files (core.search_artifacts, "
            "core.artifact_read), one per file, page and section, and links from core.web_search, bundle tools' "
            "sources and MCP resource links, one per URL or record; empty when no tool gave any"
        ),
    )
    stop_reason: Optional[str] = Field(
        default=None,
        description=(
            'How the agent turn ended (issue #188). Budget stops use max_iterations or max_model_calls — clients should offer Continue (continue_after_budget or the typed continue message). Suspended is a handback (same budget on resume), not Continue. Cancelled means the turn was stopped; it is not an error.'
        ),
        json_schema_extra={"example": "max_iterations"},
    )
    joined_turn: Optional[JoinedTurn] = Field(
        default=None,
        description="Set when a turn was already running and the message joined it: the content is that turn's reply",
    )


# Config fields a request's ``overrides`` may set for its turn.
_CONFIG_OVERRIDE_KEYS = frozenset(
    {"model_provider", "model_name", "model_profile_name", "enable_thinking", "reasoning_effort"}
)
def _caller_overrides(overrides: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The turn keys a request's ``overrides`` sets (``TurnOverrides``); refuses a value it does not accept,
    such as a limit that is not a positive number. Other keys are ignored."""
    picked = {key: overrides[key] for key in TURN_OVERRIDE_KEYS if overrides and overrides.get(key) is not None}
    try:
        return TurnOverrides(**picked).model_dump(exclude_none=True)
    except ValidationError as e:
        problem = e.errors()[0]
        raise PublicErrorException(
            public_error(
                PublicErrorCode.INVALID_REQUEST,
                message=f"overrides.{problem['loc'][0]}: {problem['msg']}; a request can only lower a limit.",
            )
        ) from e


def _caller_context(raw: Optional[Dict[str, Any]], agent_id: str) -> Dict[str, Any]:
    """The keys of a request's ``context`` a caller may set (``REQUEST_CONTEXT_KEYS``)."""
    kept = {key: value for key, value in (raw or {}).items() if key in REQUEST_CONTEXT_KEYS}
    dropped = sorted(key for key in (raw or {}) if key not in REQUEST_CONTEXT_KEYS)
    if dropped:
        logger.warning("chat_context_keys_dropped", agent_id=agent_id, keys=dropped)
    return kept


@contextmanager
def _config_overrides(stack: Any, overrides: Optional[Dict[str, Any]]) -> Iterator[None]:
    """Apply a request's config overrides to the stack for one turn, then restore them."""
    previous: Dict[str, Any] = {}
    try:
        for key, value in (overrides or {}).items():
            if key in _CONFIG_OVERRIDE_KEYS and hasattr(stack.config, key):
                current = getattr(stack.config, key)
                setattr(stack.config, key, value)
                previous[key] = current
    except (TypeError, ValueError) as e:
        for key, value in previous.items():
            setattr(stack.config, key, value)
        raise PublicErrorException(
            public_error(PublicErrorCode.INVALID_REQUEST, message="An override has a value that is not valid.")
        ) from e
    try:
        yield
    finally:
        for key, value in previous.items():
            setattr(stack.config, key, value)


async def _require_own_conversation(principal: Principal, conversation_id: Optional[str]) -> None:
    """Refuse another principal's conversation before any work (a conversation id is a capability)."""
    if not conversation_id:
        return
    project_id, tenant_id, principal_id = get_principal_context(principal)
    try:
        await asyncio.to_thread(
            require_not_owned_by_other_sync,
            project_id=project_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            conversation_id=conversation_id,
        )
    except Exception as e:
        if is_conversation_access_denied(e):
            raise PublicErrorException(public_error_for(e)) from e
        raise


def _with_continue_message(msgs: List[CoreMessage]) -> List[CoreMessage]:
    """Messages ending with the typed Continue text (issue #188: a new turn with a fresh budget)."""
    last = msgs[-1] if msgs else None
    if (
        last is not None
        and getattr(last, "role", None) == "user"
        and str(getattr(last, "content", "") or "").strip() == CONTINUE_AFTER_BUDGET_USER_MESSAGE
    ):
        return msgs
    return list(msgs) + [CoreMessage(role="user", content=CONTINUE_AFTER_BUDGET_USER_MESSAGE)]


def _require_surface(surface_id: str, agent_id: str, agent_config: Any, tenant_id: str) -> str:
    """The surface id in ``tenant_id``'s catalog when the agent may use it; raises ``PublicErrorException`` otherwise."""
    from ....core.surfaces import SurfaceRegistryError, agent_surface

    try:
        return agent_surface(surface_id, qualified_agent_id=agent_id, agent_config=agent_config, tenant_id=tenant_id)
    except SurfaceRegistryError as e:
        raise PublicErrorException(public_error(PublicErrorCode.INVALID_REQUEST, message=str(e))) from e
    except Exception as e:
        logger.error("chat_surface_check_failed", surface_id=surface_id, agent_id=agent_id, error=str(e),
                     error_type=type(e).__name__, exc_info=True)
        raise PublicErrorException(public_error(PublicErrorCode.INTERNAL_ERROR)) from e


async def _turn_frames(
    stack: Any,
    msgs: List[CoreMessage],
    context: Dict[str, Any],
    overrides: Optional[Dict[str, Any]],
    principal: Principal,
    *,
    source: str,
    delivery: Optional[Delivery] = None,
) -> AsyncGenerator[Tuple[str, Dict[str, Any], Optional[str]], None]:
    """The client frames of one turn, for SSE and the WebSocket alike: ``(name, body, entry id)``.

    The entry id is the task stream entry the frame came from (the SSE
    ``id:`` line; a client reattaches to the turn through
    ``GET /api/v1/tasks/{task_id}/events`` with ``Last-Event-ID``), or None
    for a frame the route made itself. A failure after the turn started is
    an ``error`` frame. A client that leaves does not end the turn: it runs
    to its ``end`` (or ``suspended``), its reply lands in the conversation,
    and the client reattaches or reads the history. Stop is an explicit
    ``POST /api/v1/tasks/{task_id}/cancel``.

    A message that joined a running turn (``delivery``) reads that turn's
    frames instead, after a ``steered`` frame.
    """
    task_id: Optional[str] = None
    running = False
    try:
        if delivery is not None and delivery.outcome == "joined":
            async with aclosing(joined_turn_frames(delivery)) as joined:
                async for joined_frame in joined:
                    yield joined_frame
            return
        with _config_overrides(stack, overrides):
            async for ev in stack.orchestrator.stream_events(stack, msgs, context=context):
                if ev.get("event") == "task_created" and ev.get("task_id"):
                    # The route's own first frame: the turn's task, so a client can Stop or reattach
                    # before any other frame (the orchestrator's event is not a stream record).
                    task_id = ev.get("task_id")
                    yield "task_created", {"task_id": task_id}, None
                    continue
                frame = _client_frame(ev, task_id)
                if frame is None:
                    continue
                running = running or bool(ev.get("_entry_id"))
                yield frame[0], frame[1], ev.get("_entry_id")
                await note_shown(frame[0], frame[1], get_principal_context(principal)[1])
    except Exception as e:
        logger.error("chat_stream_failed", source=source, task_id=task_id, error=str(e), exc_info=True)
        error_frame = _client_frame(turn_error_event(e, task_id=task_id), task_id)
        if error_frame is not None:
            yield error_frame[0], error_frame[1], None
    if delivery is not None and not running:
        await asyncio.to_thread(free_unstarted, delivery)


async def _deliver(
    req: ChatRequest, principal: Principal, msgs: List[CoreMessage], context: Dict[str, Any], stack: Any,
    trace_id: Optional[str] = None,
) -> Tuple[Dict[str, Any], Optional[Delivery]]:
    """Hand the request's message to its conversation; the turn's context, and what became of the message.

    A request without a conversation has nobody else's turn to meet: it runs as it is.
    """
    conversation_id = (req.conversation_id or "").strip()
    if not conversation_id:
        return context, None
    project_id, tenant_id, principal_id = get_principal_context(principal)
    delivery = await asyncio.to_thread(
        deliver, Owner(tenant_id, project_id, principal_id), conversation_id, msgs, context,
        if_running=req.if_running, asked_agent=bool((req.agent_id or "").strip()), task_id=trace_id or "",
    )
    if delivery.outcome != "started":
        return context, delivery
    # The turn runs as the task and the command the conversation's marker names.
    setattr(stack, "_current_trace_id", delivery.task_id)
    return {**context, "turn_loop_id": delivery.loop_id}, delivery


def _queued(delivery: Delivery) -> QueuedMessage:
    return QueuedMessage(conversation_id=delivery.conversation_id, message_id=delivery.message_id,
                         place=delivery.place, running_task_id=delivery.task_id or None)


async def _joined_reply(delivery: Delivery) -> ChatResponse:
    """The reply of the turn a message joined, for a request that does not stream."""
    task_id = delivery.task_id
    body: Dict[str, Any] = {}
    async with aclosing(joined_turn_frames(delivery)) as frames:
        async for name, body, _entry_id in frames:
            task_id = str(body.get("task_id") or task_id)
            if name == "error" and body.get("code"):
                raise PublicErrorException(public_error_from_event(body))
            if name in ("end", "suspended"):
                break
    citations = body.get("citations")
    return ChatResponse(
        content=str(body.get("content") or ""), citations=citations if isinstance(citations, list) else [],
        stop_reason=str(body.get("stop_reason") or "") or None,
        joined_turn=JoinedTurn(task_id=task_id, message_id=delivery.message_id, not_applied=delivery.not_applied),
    )


async def _prepare_turn(
    req: ChatRequest,
    principal: Principal,
    requested_role: Optional[str],
    cfg: Any,
) -> Tuple[List[CoreMessage], Dict[str, Any]]:
    """The messages and context of the turn a chat request asks for.

    ``POST /api/v1/chat`` and the WebSocket both call it, so a turn runs the
    same checks either way. Raises ``PublicErrorException`` when the request
    cannot run: another principal's conversation, Continue without a
    conversation, an unknown agent, a surface the agent may not use.
    """
    from ....core.distributed.tenant_keys import is_platform_tenant_id

    if is_platform_tenant_id(principal.tenant_id):
        raise PublicErrorException(
            public_error(
                PublicErrorCode.ACCESS_DENIED,
                message="Chat runs in an organization; the 'platform' tenant holds no conversations. "
                        "Platform staff sign in to the 'operator' organization.",
            )
        )
    await _require_own_conversation(principal, req.conversation_id)

    # Canonical messages keep per-message agent ids for prepare_context merge (issue #138).
    msgs = _to_core_messages(req.messages)
    if req.continue_after_budget:
        if not (req.conversation_id or "").strip():
            raise PublicErrorException(
                public_error(
                    PublicErrorCode.INVALID_REQUEST,
                    message="continue_after_budget requires conversation_id so the new turn continues the same conversation.",
                )
            )
        msgs = _with_continue_message(msgs)

    # Resolve aliases / empty (None/"default" → core.default) so the turn and the
    # conversation registry always name a concrete agent; unknown is agent_not_found.
    tenant_id = get_principal_context(principal)[1]
    named_agent = await _conversation_agent(principal, req) or req.agent_id
    agent_id, agent_config, agents_read = await asyncio.to_thread(_chat_agent, named_agent, tenant_id)
    if agents_read and agent_config is None:
        raise PublicErrorException(
            public_error(PublicErrorCode.AGENT_NOT_FOUND, message=f"Agent '{agent_id}' was not found.")
        )

    # X-Role can only select a role the principal holds; it never adds one.
    context: Dict[str, Any] = {
        "agent_id": agent_id,
        "conversation_id": req.conversation_id,
        "principal_roles": verified_principal_roles(principal, requested_role),
        "role": held_role(principal, requested_role),
        # Workers boot with their own MOTET_MEMORY_AGENT_SCOPE_MODE; stamp the
        # API Config mode so prepare_context / hybrid_retrieve honor caller policy.
        "memory_agent_scope_mode": str(getattr(cfg, "memory_agent_scope_mode", "prefer") or "prefer"),
        # Same for MOTET_MEMORY_TOOLS_STARTING (store and recall in every turn's tools).
        "memory_tools_starting": bool(getattr(cfg, "memory_tools_starting", False)),
    }
    if req.continue_after_budget:
        # agent_turn rehydrates the budget_continue checkpoint (fresh budget).
        context["continue_after_budget"] = True
    # A person an identity provider signed in runs on that provider's surfaces and sets no overrides.
    refuse_turn_overrides(principal, req.overrides)
    surface_id = await asyncio.to_thread(provider_surface, principal, req.surface_id)
    if surface_id:
        if not agents_read:
            # The agent's surface list could not be read, and the turn would drop a surface it may not use.
            raise PublicErrorException(public_error(PublicErrorCode.UNAVAILABLE))
        context["surface_id"] = await asyncio.to_thread(_require_surface, surface_id, agent_id, agent_config, tenant_id)
    if req.prefilled_tool_calls:
        # ADR-0111: caller-supplied first tool call(s); a single object is a one-element list.
        prefilled = req.prefilled_tool_calls
        context["prefilled_tool_calls"] = prefilled if isinstance(prefilled, list) else [prefilled]
    context.update(_caller_context(req.context, agent_id))
    context.update(_caller_overrides(req.overrides))
    msgs, mentions = await _mentioned(principal, req, msgs)
    if mentions:
        context["mentions"] = mentions
    return msgs, context


_SSE_EVENT_NAMES = (
    "token, thinking, turn, usage, agent_turn_start, agent_turn_complete, "
    "reasoning_step, conversation_analyzed, workflow_step, "
    "tool_execution_started, tool_execution_completed, tool_execution_failed, "
    "auth_required, mcp_not_installed, seat_budget_full, keep_awake_offer, conversation_offer, steered, steer_taken, and one terminal frame: end, suspended or error"
)


@router.post(
    "",
    summary="Chat completion",
    description=(
        "Runs one agent turn. With `stream: false` the reply is a JSON `ChatResponse`. "
        "With `stream: true` it is a Server-Sent Events stream (`text/event-stream`): each frame "
        "is `event: <name>` and one `data:` line of JSON. Events: "
        f"{_SSE_EVENT_NAMES}. Frames may carry `agent_id` (qualified agent id, e.g. "
        "`core.default`) and, in nested loops, `parent_agent_id`. A failure during the stream is "
        "an `error` frame with a user-safe message, `code`, `retryable` and `retry_after_seconds`. "
        "The developer guide's Chat stream reference (Streaming Responses) lists every field of "
        "every frame. Each inbound message may include `agent_id` to round-trip assistant "
        "provenance from conversation history. A message sent to a conversation whose agent is still "
        "working joins that turn (`steered`, then the turn's frames and its reply); `if_running` asks "
        "for something else."
    ),
    response_model=ChatResponse,
    response_description="The reply as JSON, or an SSE stream of chat frames when stream is true",
    responses={
        200: {
            "description": (
                "`application/json`: the reply (`stream: false`). `text/event-stream`: the turn's "
                f"frames (`stream: true`): {_SSE_EVENT_NAMES}. Failures during a stream arrive as "
                "an `error` frame."
            ),
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                    "example": (
                        'event: turn\ndata: {"state": "THINKING", "agent_id": "core.default"}\n\n'
                        'event: token\ndata: {"t": "Hello", "agent_id": "core.default"}\n\n'
                        'event: end\ndata: {"content": "Hello", "stop_reason": "stop", '
                        '"agent_id": "core.default", "task_id": "task-xyz789"}\n\n'
                    ),
                }
            },
        },
        202: {"description": "The message waits for a turn of its own (`if_running: queue`)", "model": QueuedMessage},
        403: {"description": "Conversation owned by another principal, or agent not allowed for the caller's role"},
        404: {"description": "Unknown agent (code agent_not_found)"},
        409: {"description": (
            "A turn is running and this request cannot join it: `if_running: refuse`, or it asks for client tools, "
            "an output contract, a prefilled call, Continue, or another agent or surface (code turn_running, with "
            "the turn's task_id); or the conversation's queue is full (code queue_full)")},
        500: {"description": "The turn failed (code turn_failed or internal_error)"},
        503: {"description": "Tenant waking, no worker available, or service recovering; retry after Retry-After seconds"},
        504: {"description": "The turn timed out (code timeout)"},
    },
)
async def chat(
    request: Request,
    req: ChatRequest = Body(...),
    role: Optional[str] = Header(default=None, alias="X-Role"),
    principal: Principal = Depends(get_current_principal)
):
    """
    Chat completion.
    
    Provides chat completions with support for:
    - Non-streaming responses (default)
    - Streaming responses via Server-Sent Events (SSE) when stream=true
    - Conversation history via conversation_id
    - Planner mode for complex multi-step reasoning
    - Config overrides for request-specific settings
    - X-Role selects one of the caller's own roles; it never adds one
    
    **Streaming Mode:**
    When stream=true, returns an SSE stream: tokens, thinking, turn state,
    usage, reasoning and workflow steps, tool calls, lifecycle frames, and one
    terminal frame (``end``, ``suspended`` or ``error``).

    Stream **data** lines are JSON. Frames may include **agent_id**, the
    qualified registry id of the agent the frame belongs to (e.g.
    ``core.default``); omitted when unknown. Frames never carry internal ids
    or exception text: a failed tool call or workflow step has ``code``, a
    user-safe ``error``, ``retryable`` and ``error_ref``.
    
    **Session Management:**
    Provide conversation_id to:
    - Retrieve previous conversation history automatically
    - Store new messages in the session
    - Enable memory tagging for recall
    
    Args:
        req: Chat request with messages and options
        request: FastAPI request object for identity/tenant info
        role: X-Role header; used only when the caller holds that role
        principal: Authenticated principal (from JWT, service account, or headers)
        
    Returns:
        ChatResponse with content (non-streaming) or StreamingResponse (streaming)
        
    **Errors:**
    Failures carry ``code``, a user-safe message and a retry hint: an HTTP
    error body (``detail``, ``code``, ``retryable``, ``retry_after_seconds``)
    on the non-streaming path, an SSE ``error`` frame once a stream started.

    Raises:
        HTTPException: 401 if authentication fails, 404 for an unknown agent,
            503/504 when the turn cannot run, 500 if it fails
    """
    
    try:
        from ....core.stack import MotetStack
        from ....core.config import own_config
        from ....core.observability import trace_store as tracing
        import time as _t

        logger.info(
            "chat_request",
            stream=req.stream,
            num_messages=len(req.messages),
            continue_after_budget=bool(req.continue_after_budget),
        )
        cfg = own_config()
        apply_principal_to_config(cfg, principal)
        # Before any stack or stream: a refusal is still an HTTP status.
        msgs, chat_context = await _prepare_turn(req, principal, role, cfg)
        stack = MotetStack(cfg)
        attach_principal_to_stack(stack, principal)
        trace_id = getattr(request.state, "trace_id", None) if request else None
        chat_context, delivery = await _deliver(req, principal, msgs, chat_context, stack,
                                                trace_id if req.stream else None)
        if delivery is not None and delivery.outcome == "queued":
            return JSONResponse(_queued(delivery).model_dump(mode="json"), status_code=202)
        if delivery is not None and delivery.outcome == "joined" and not req.stream:
            return await _joined_reply(delivery)

        if not req.stream:
            _t0 = _t.perf_counter()
            try:
                with _config_overrides(stack, req.overrides):
                    resp = await stack.chat(msgs, context=chat_context)
            except Exception:
                if delivery is not None:
                    await asyncio.to_thread(free_unstarted, delivery)
                raise
            logger.info(
                "chat_model_done",
                total_ms=round((_t.perf_counter() - _t0) * 1000, 2),
                content_len=len(resp.content),
            )
            try:
                if trace_id:
                    tracing.record_event(trace_id, {"kind": "chat_final", "content_len": len(resp.content)})
            except Exception as e:
                logger.debug("Tracing failed", error=str(e))

            raw_response = resp.raw if isinstance(resp.raw, dict) else {}
            stop_reason = raw_response.get("stop_reason")
            citations = raw_response.get("citations")
            return ChatResponse(
                content=resp.content,
                citations=citations if isinstance(citations, list) else [],
                stop_reason=str(stop_reason) if stop_reason else None,
            )

        # The task id is the request's trace id.
        if delivery is None:
            setattr(stack, "_current_trace_id", trace_id)

        async def event_stream() -> AsyncGenerator[bytes, None]:
            """The turn's frames as Server-Sent Events."""
            async with aclosing(
                _turn_frames(stack, msgs, chat_context, req.overrides, principal, source="sse", delivery=delivery)
            ) as frames:
                async for name, body, entry_id in frames:
                    yield _sse_line(name, body, entry_id=entry_id)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no"
            }
        )
        
    except HTTPException:
        raise
    except PublicErrorException as e:
        raise PublicHTTPException(e.error) from e
    except Exception as e:
        # A cross-principal conversation_id (issue #139) maps to 403 here too.
        logger.error("Chat failed", error=str(e), error_type=type(e).__name__, exc_info=True)
        raise PublicHTTPException(public_error_for(e, default=PublicErrorCode.TURN_FAILED)) from e


@router.websocket("/ws")
async def ws_chat(ws: WebSocket):
    """
    WebSocket endpoint for real-time chat.

    The same turns as ``POST /api/v1/chat``, over one socket: authenticated
    the same way, from the handshake headers (``Authorization``: a JWT, an
    ``sa_*`` service account token or the configured API key; ``X-Role``
    selects one of the caller's own roles), with each request message the
    REST request body.

    **Message Format:**
    ```json
    {
    "messages": [{"role": "user", "content": "Hello"}],
    "conversation_id": "conv-123",
    "agent_id": "core.default"
    }
    ```
    Every field of the REST body applies (``agent_id``, ``conversation_id``,
    ``surface_id``, ``context``, ``overrides``, artifact RAG options,
    ``prefilled_tool_calls``, ``continue_after_budget``). The socket always
    streams, so ``stream`` is ignored.

    **Messages sent:**
    Every message is ``{"event": <name>, "data": {...}}``: the same frames,
    names and bodies as the SSE stream of ``POST /api/v1/chat``. A request
    the REST route would refuse (an unknown agent, another principal's
    conversation, an invalid body) is one ``error`` message and the socket
    stays open. A message sent while a turn runs is handled at once: it
    joins that turn, whose frames already come on this socket and now carry
    a ``steered`` frame, or, as ``if_running`` asks, is a ``queued``
    message or an ``error`` with code ``turn_running``. A turn goes on when
    the socket closes; stop it with ``POST /api/v1/tasks/{task_id}/cancel``.

    Args:
        ws: WebSocket connection
    """
    from ....core.stack import MotetStack
    from ....core.config import own_config
    from ....core.security.ratelimit import RateLimiter

    await ws.accept()
    try:
        principal = await principal_for_connection(ws)
    except HTTPException as e:
        await _ws_send_frame(
            ws, "error", public_error(PublicErrorCode.ACCESS_DENIED, message=str(e.detail)).sse_body()
        )
        await ws.close(code=4401 if e.status_code == 401 else 4403)
        return

    try:
        cfg = own_config()
        apply_principal_to_config(cfg, principal)
        RateLimiter(
            backend=cfg.rate_limit_backend,
            redis_url=cfg.redis_url if cfg.rate_limit_backend == "redis" else None,
            limit_per_minute=cfg.rate_limit_per_minute,
        ).check(principal.id)
        requested_role = ws.headers.get("X-Role")
        sending = asyncio.Lock()
        #: The turns whose frames a request on this socket reads: a message that joined one of them adds no second copy.
        read_here: Set[str] = set()

        async def send(name: str, body: Dict[str, Any], entry_id: Optional[str] = None) -> None:
            async with sending:
                await _ws_send_frame(ws, name, body, entry_id)

        async def run(req: ChatRequest) -> None:
            """One request message: its turn's frames, or what became of its message."""
            mine: Set[str] = set()
            try:
                turn_cfg = own_config()
                apply_principal_to_config(turn_cfg, principal)
                msgs, context = await _prepare_turn(req, principal, requested_role, turn_cfg)
                stack = MotetStack(turn_cfg)
                attach_principal_to_stack(stack, principal)
                context, delivery = await _deliver(req, principal, msgs, context, stack)
                if delivery is not None and delivery.outcome == "queued":
                    await send("queued", _queued(delivery).model_dump(mode="json"))
                    return
                task_id = ""
                async with aclosing(_turn_frames(stack, msgs, context, req.overrides, principal, source="ws",
                                                 delivery=delivery)) as frames:
                    async for name, body, entry_id in frames:
                        if name in ("task_created", "steered") and body.get("task_id"):
                            task_id = str(body["task_id"])
                            if task_id not in read_here:
                                read_here.add(task_id)
                                mine.add(task_id)
                        if not task_id or task_id in mine:
                            await send(name, body, entry_id)
            except PublicErrorException as e:
                await send("error", e.error.sse_body())
            except WebSocketDisconnect:
                logger.info("chat_socket_closed_during_turn")
            except Exception as e:
                logger.error("chat_socket_turn_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
                await send("error", public_error_for(e, default=PublicErrorCode.TURN_FAILED).sse_body())
            finally:
                read_here.difference_update(mine)

        requests: Set[asyncio.Task[None]] = set()
        try:
            while True:
                try:
                    req = ChatRequest.model_validate(await ws.receive_json())
                except ValidationError as e:
                    fields = ", ".join(".".join(str(part) for part in err["loc"]) for err in e.errors())
                    await send(
                        "error",
                        public_error(PublicErrorCode.INVALID_REQUEST, message=f"The request is not valid: {fields}.").sse_body(),
                    )
                    continue
                task = asyncio.create_task(run(req))
                requests.add(task)
                task.add_done_callback(requests.discard)
        finally:
            for task in requests:
                task.cancel()

    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected")
        return
    except Exception as e:
        logger.error("WebSocket chat error", error=str(e), exc_info=True)
        try:
            await _ws_send_frame(
                ws, "error", public_error_for(e, default=PublicErrorCode.TURN_FAILED).sse_body()
            )
            await ws.close(code=1011)  # Internal error
        except Exception:
            pass  # best-effort error send; client may be gone
        return
