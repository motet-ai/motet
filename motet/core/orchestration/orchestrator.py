"""
Motet - Distributed Orchestrator

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Distributed orchestrator entrypoint used by the stack and chat API. It builds
    turn commands, executes them through the distributed invoker, and streams
    events/tokens back to callers via a dedicated Redis stream consumer.
    Forwards the terminal `suspended` event and ends
    the stream on it, mirroring `end`/`error`. Forwards ``usage`` after each
    priced model fold (running token envelope plus optional ``cost_usd``).

Dependencies:
    - Distributed command system and global invoker
    - Redis-backed task stream consumption
    - Event observers and global event bus
    - Encrypted stream envelopes for payload security

Usage:
    from motet.core.orchestration.orchestrator import DistributedOrchestrator

    orchestrator = DistributedOrchestrator()
    response = await orchestrator.run(stack, messages)

Notes:
    - All execution goes through distributed command dispatch
    - Stream consumer (_consume_command_stream) handles Redis XREAD, envelope
      decryption, and event-type dispatch — extracted for testability
    - Provides async response and streaming interfaces (run, stream_events)
    - run (the non-streaming reply) keeps the text of the conversation's
      agent only: the agent whose ``agent_turn_start`` comes first with no
      ``parent_agent_id``. A nested turn's tokens (an invited panelist, a
      spawned helper, a workflow step's agent) carry ``parent_agent_id`` or
      another ``agent_id`` and are left out, so turns running at once never
      mix into the reply.
    - stream_events yields {"event": "task_created", "task_id": ...} before the
      turn is dispatched, so a streaming route can cancel the task when its
      client disconnects; consumers ignore events they do not handle
    - Every ``error`` event comes from ``turn_error_event`` and carries the
      public error contract: ``code``, the user-safe message as ``error``,
      ``retryable`` and ``retry_after_seconds``, plus ``task_id``. The
      internal reason is logged (``chat_turn_error``), never sent.
    - A turn stopped by a cancel is not an error: the stream ends with
      ``end`` and ``stop_reason: "cancelled"`` when no terminal event came.
    - Every ``stream_event`` record is encrypted, so the reader builds each
      named event from the decrypted payload only. Events never carry the
      record's routing fields (``timestamp``, ``command_id``, ``tenant_id``,
      ``project_id``); an unnamed plaintext record (``task_cancelled``) passes
      through with its own fields. ``agent_turn_start`` and
      ``agent_turn_complete`` add ``task_id``. A nested turn that failed sends
      ``agent_turn_complete`` with empty ``final_response``, as ``end`` does.
    - A record that does not decrypt (``RecordUnreadable``) ends the stream
      with an ``error`` event, code ``record_unreadable``; it is never
      skipped. A KEK that could not be fetched raises out of the stream.
    - ``run`` raises ``PublicErrorException`` for a failed turn; it never
      returns an error as the agent's reply. An ``end`` with
      ``stop_reason: "error"`` is forwarded with empty ``content``.
"""

import asyncio
import uuid
from typing import Any, Dict, List, Optional, AsyncGenerator, cast
from pydantic import BaseModel
from enum import Enum
import structlog

from motet.core.commands.public_errors import (
    PublicErrorCode,
    PublicErrorException,
    envelope_error,
    is_cancellation,
    public_error_for,
)
from motet.core.security.record_errors import RecordUnreadable
from motet.core.types import Message
from motet.core.constants import DEFAULT_REDIS_URL
from motet.core.commands.distributed import DistributedCommand
from motet.core.utils.redis_decode import stream_field_text
# Turn state and orchestrator config are defined locally for this module.
class TurnState(Enum):
    """Turn execution states"""
    PREPARING = "PREPARING"
    THINKING = "THINKING"
    RESPONDING = "RESPONDING"
    COMPLETING = "COMPLETING"

class OrchestrationConfig(BaseModel):
    """Configuration for orchestration behavior"""
    enable_observers: bool = True

from ..workers import global_invoker

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Module-level helpers for Redis stream field parsing (used by the stream
# consumer inside DistributedOrchestrator).
# ---------------------------------------------------------------------------

# Record parsing is shared with GET /api/v1/tasks/{task_id}/events
# (``stream_entries``); the names stay importable from here.
from motet.core.orchestration.stream_entries import (  # noqa: E402
    entry_event as _entry_event,
    public_error_from_event,
    turn_error_event,
    with_stream_agent_id as _with_stream_agent_id,
)


def _from_nested_turn(ev: Dict[str, Any], root_agent: Optional[str]) -> bool:
    """True when a stream event belongs to a turn nested in the conversation's agent's turn."""
    if ev.get("parent_agent_id"):
        return True
    agent = ev.get("agent_id")
    return bool(agent and root_agent and agent != root_agent)


class DistributedOrchestrator:
    """
    Main orchestrator for distributed AI stack operations.
    
    Responsibilities:
    - Build and dispatch turn commands via the distributed invoker
    - Consume the Redis task stream and yield decoded events
    - Provide convenience facades (run, stream_events, stream)
    - Initialize event-bus observers for cross-cutting concerns
    """
    
    def __init__(
        self,
        redis_url: str = DEFAULT_REDIS_URL,
        config: Optional[OrchestrationConfig] = None,
    ):
        self.redis_url = redis_url
        self.config = config or OrchestrationConfig()
        
        # Request-scoped stack reference (identity/config source for a turn).
        self.local_stack = None
        
        # Core orchestration patterns - using pure distributed invoker
        self.command_invoker = global_invoker
        
        # Observers
        self.observers = []
        
        # Turn-based state management
        self.state: TurnState = TurnState.PREPARING
    
    async def initialize(self, local_stack=None):
        """Initialize the distributed orchestrator."""
        self.local_stack = local_stack
        
        # Initialize observers for event bus integration.
        await self._initialize_observers(local_stack)
        logger.debug("distributed_orchestrator_initialized")
    
    async def _maybe_publish_event(self, payload: Dict[str, Any]) -> None:
        """Publish event to global bus for /events endpoint compatibility."""
        try:
            from ..workers import global_bus
            global_bus.publish(payload)
        except Exception as e:
            logger.debug("event_publish_failed", kind=payload.get("kind"), error=str(e), exc_info=True)
            # Don't fail on event publishing
    
    def execute_command(self, command: DistributedCommand) -> Dict[str, Any]:
        """Execute distributed command via pure distributed invoker with full observability."""
        return self.command_invoker.execute_command(command)
    
    # ------------------------------------------------------------------
    # Stream consumer — reads the Redis task stream, decrypts envelopes,
    # dispatches typed events, and yields them to callers.
    # ------------------------------------------------------------------

    async def _consume_command_stream(
        self,
        task_id: str,
        conversation_id: str,
        turn_task: asyncio.Task,
        tenant_id: Optional[str] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Read the Redis task stream for *task_id* and yield decoded events.

        Handles encrypted envelope decryption (ADR-0050) and translates
        stream entries into the standard event dicts consumed by callers
        of ``stream_events`` and ``run``.
        """
        from motet.core.distributed.tenant_keys import task_response_stream

        stream_key = task_response_stream(tenant_id, task_id)
        from ..distributed.redis_manager import get_redis_client
        redis_client = get_redis_client()

        last_id = "0"
        stream_ended = False
        current_state = TurnState.PREPARING

        try:
            while not stream_ended:
                streams = await redis_client.xread({stream_key: last_id}, count=25, block=1000)

                if not streams:
                    if turn_task.done():
                        break
                    continue

                for _stream_name, messages_list in streams:
                    for message_id, fields in messages_list:
                        last_id = message_id

                        event = stream_field_text(fields, "event")
                        envelope_str = stream_field_text(fields, "_envelope")

                        command_id_norm = stream_field_text(fields, "command_id")
                        project_id_norm = stream_field_text(fields, "project_id") or "default"
                        tenant_id_norm = stream_field_text(fields, "tenant_id") or ""

                        payload: Dict[str, Any] = {}
                        if envelope_str:
                            try:
                                from motet.core.security.envelope_decode_helpers import (
                                    decode_command_stream_envelope,
                                )
                                payload = decode_command_stream_envelope(
                                    envelope_json=envelope_str,
                                    stream_key=stream_key,
                                    event=event,
                                    task_id=task_id,
                                    command_id=command_id_norm,
                                    tenant_id=tenant_id_norm,
                                    project_id=project_id_norm,
                                )
                            except RecordUnreadable as e:
                                # A frame that does not open is never skipped as if it
                                # were not there (a lost ``end`` would hang the stream,
                                # a lost ``token`` would cut the reply): the turn's
                                # stream ends with ``record_unreadable``.
                                yield _with_stream_agent_id(turn_error_event(e, task_id=task_id), fields)
                                stream_ended = True
                                break

                        ev = _entry_event(event, payload, fields, task_id=task_id)
                        # The stream entry id, for the SSE ``id:`` line (reattach with
                        # Last-Event-ID); private, stripped by the frame builder.
                        ev["_entry_id"] = str(last_id.decode() if isinstance(last_id, bytes) else last_id)

                        if event == "turn":
                            state = ev.get("state", "")
                            if state == "PREPARING":
                                current_state = TurnState.PREPARING
                            elif state == "THINKING":
                                current_state = TurnState.THINKING
                            elif state == "RESPONDING":
                                current_state = TurnState.RESPONDING
                            elif state == "COMPLETING":
                                current_state = TurnState.COMPLETING
                            self.state = current_state

                            await self._maybe_publish_event({
                                "kind": "task_state_changed",
                                "source": "distributed_orchestrator",
                                "task_id": task_id,
                                "new_state": state,
                                "conversation_id": conversation_id,
                            })
                            yield ev

                        elif event == "end":
                            await self._maybe_publish_event({
                                "kind": "task_completed",
                                "source": "distributed_orchestrator",
                                "task_id": task_id,
                                "final_state": "completed",
                                "conversation_id": conversation_id,
                                "response_length": len(ev.get("content") or ""),
                            })
                            yield ev
                            stream_ended = True
                            break

                        elif event == "suspended":
                            # ADR-0127: turn suspended on externally-owned tool
                            # calls — terminal for this stream (like `end`), but
                            # the turn resumes later via resume_turn.
                            await self._maybe_publish_event({
                                "kind": "task_suspended",
                                "source": "distributed_orchestrator",
                                "task_id": task_id,
                                "final_state": "suspended",
                                "conversation_id": conversation_id,
                                "checkpoint_id": str(payload.get("checkpoint_id") or ""),
                            })
                            yield ev
                            stream_ended = True
                            break

                        elif event == "error":
                            yield ev
                            stream_ended = True
                            break

                        else:
                            # agentic_loop_error and model_error are yielded as ``error``
                            # without ending the stream, so ``end`` still arrives and the
                            # turn can persist.
                            yield ev

            await turn_task
        finally:
            await redis_client.close()

    async def run(self, stack, messages: List[Message], context: Optional[dict] = None):
        """Run a turn and aggregate streamed tokens into a final response (ADR-0078: uses stream_events path)."""
        task_id = getattr(stack, '_current_trace_id', None) or str(uuid.uuid4())

        final_text_parts: List[str] = []
        final_metadata: Dict[str, Any] = {}
        root_agent: Optional[str] = None
        try:
            async for ev in self.stream_events(stack, messages, context=context):
                if ev.get("event") == "agent_turn_start" and root_agent is None and not ev.get("parent_agent_id"):
                    root_agent = str(ev.get("agent_id") or "") or None
                if ev.get("event") == "token":
                    if _from_nested_turn(ev, root_agent):
                        continue
                    data = ev.get("data")
                    if isinstance(data, str):
                        final_text_parts.append(data)
                elif ev.get("event") == "end":
                    # We can also get the final content from the end event
                    final_content = ev.get("content")
                    if final_content and not final_text_parts:
                        final_text_parts.append(final_content)
                    final_metadata = {
                        k: v
                        for k, v in ev.items()
                        if k not in {"event", "content"}
                    }
                elif ev.get("event") == "suspended":
                    # ADR-0127: terminal handback — keep checkpoint_id and
                    # handed_back_tool_calls in raw metadata so non-streaming
                    # callers (e.g. the OpenAI facade) can return tool_calls.
                    final_content = ev.get("content")
                    if final_content and not final_text_parts:
                        final_text_parts.append(final_content)
                    final_metadata = {
                        k: v
                        for k, v in ev.items()
                        if k not in {"event", "content"}
                    }
                    final_metadata["suspended"] = True
                elif ev.get("event") == "error":
                    err = public_error_from_event(ev)
                    from motet.core.conversations.ownership import (
                        ACCESS_DENIED_MESSAGE,
                        ConversationAccessDenied,
                    )

                    if err.message == ACCESS_DENIED_MESSAGE:
                        raise ConversationAccessDenied(err.message)
                    raise PublicErrorException(err)
            
            final_response = "".join(final_text_parts)

            # Prefer the turn-aggregated usage envelope from agent_turn's terminal
            # end event (ADR-0125). Fall back to leaving usage unset when absent.
            usage = final_metadata.get("usage")
            usage_in: Optional[int] = None
            usage_out: Optional[int] = None
            if isinstance(usage, dict):
                if usage.get("prompt_tokens") is not None:
                    usage_in = int(usage.get("prompt_tokens") or 0)
                if usage.get("completion_tokens") is not None:
                    usage_out = int(usage.get("completion_tokens") or 0)

            # Return final response
            from motet.core.types import Response
            return Response(
                content=final_response,
                usage_tokens_input=usage_in,
                usage_tokens_output=usage_out,
                raw={"task_id": task_id, "streaming_path": True, **final_metadata},
            )

        except Exception as e:
            from motet.core.conversations.ownership import (
                ConversationAccessDenied,
                is_conversation_access_denied,
            )

            # Issue #139: never soft-swallow ownership denials into a 200 chat reply.
            if isinstance(e, ConversationAccessDenied) or is_conversation_access_denied(e):
                raise ConversationAccessDenied(str(e)) from e
            if isinstance(e, PublicErrorException):
                raise

            logger.error(
                "distributed_orchestrator_run_failed",
                error=str(e),
                error_type=type(e).__name__,
                task_id=task_id,
                exc_info=True,
            )
            # A failure is never the agent's reply: raise the public error.
            raise PublicErrorException(
                public_error_for(e, default=PublicErrorCode.TURN_FAILED)
            ) from e
    
    async def stream_events(self, stack, messages: List[Message], context: Optional[dict] = None):
        """Stream events from distributed processing (ADR-0078: unified path via agent_config in context)."""
        try:
            self.local_stack = stack
            task_id = getattr(stack, "_current_trace_id", None) or str(uuid.uuid4())
            ctx = context or {}
            conversation_id = ctx.get("conversation_id", "") or getattr(stack, "_current_conversation_id", "") or ""

            # Phase 2+: always route chat turns through core.agent_turn root command.
            # Resolve empty/alias agent_id to a qualified registry key before dispatch so
            # command Inputs (and conversation registry) never show agent_id=null.
            from ..agents import resolve_agent_id

            agent_id = ctx.get("agent_id")
            if not agent_id:
                agent_cfg = ctx.get("agent_config")
                if agent_cfg and getattr(agent_cfg, "agent_id", None):
                    namespace = getattr(agent_cfg, "namespace", None) or getattr(agent_cfg, "bundle_id", None)
                    if namespace:
                        agent_id = f"{namespace}.{getattr(agent_cfg, 'agent_id', '')}"
                    else:
                        agent_id = f"core.{getattr(agent_cfg, 'agent_id', '')}"
            agent_id = resolve_agent_id(agent_id)
            if ctx.get("agent_id") != agent_id:
                ctx = dict(ctx)
                ctx["agent_id"] = agent_id

            async for event in self._stream_agent_command(
                task_id=task_id,
                conversation_id=conversation_id,
                agent_id=agent_id,
                messages=messages,
                context=ctx,
            ):
                yield event
        except Exception as e:
            logger.error(
                "distributed_orchestrator_stream_events_failed",
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            yield turn_error_event(e, task_id=getattr(stack, "_current_trace_id", None))

    async def _stream_agent_command(
        self,
        *,
        task_id: str,
        conversation_id: str,
        agent_id: Optional[str],
        messages: List[Message],
        context: dict,
    ):
        """Run core.agent_turn and consume its task stream."""
        from motet.core.orchestration.turn import agent_turn
        from motet.core.commands.command_data_classes import AgentTurnData

        principal = getattr(self.local_stack, "_principal", None)
        principal_id = getattr(principal, "id", "") or ""
        tenant_id = getattr(principal, "tenant_id", "") or ""
        project_id = getattr(principal, "project_id", "") or ""

        from motet.core.orchestration.turn.turn_context import split_turn_context, turn_request

        # The caller's options become the turn's typed context and overrides; what this route knows (the
        # verified roles, the surface, the memory policy, approvals) goes on the command's metadata, which only
        # Motet writes.
        options, stamps = split_turn_context(context or {})
        turn_options, overrides, output_contract = turn_request(options)
        # The route that claimed the conversation for this turn chose its command id: the marker names it.
        claimed = {"command_id": context["turn_loop_id"]} if context.get("turn_loop_id") else {}
        run_cmd = cast(Any, agent_turn)(
            data=AgentTurnData(
                agent_id=agent_id,
                messages=messages,
                context=turn_options,
                overrides=overrides,
                output_contract=output_contract,
            ),
            task_id=task_id,
            conversation_id=conversation_id,
            principal_id=principal_id,
            tenant_id=tenant_id,
            project_id=project_id,
            **claimed,
        )
        # The user grant minted for the turn signs these roles; the seat reads the signed list.
        run_cmd.distributed_context.metadata.update(stamps)

        # The task id goes out before dispatch so a streaming caller can cancel
        # the turn when its client disconnects (chat SSE finally block).
        yield {"event": "task_created", "task_id": task_id}

        from motet.core.conversations.ownership import (
            ConversationAccessDenied,
            is_conversation_access_denied,
        )

        turn_task = asyncio.create_task(asyncio.to_thread(self.execute_command, run_cmd))
        # end / suspended / an error already told the client how the turn ended.
        terminal = False
        try:
            async for event in self._consume_command_stream(
                task_id,
                conversation_id,
                turn_task,
                tenant_id=getattr(run_cmd.distributed_context, "tenant_id", None),
            ):
                if event.get("event") == "error" and event.get("code") == PublicErrorCode.CANCELLED.value:
                    # A stop the turn reported as an error is still a stop.
                    if terminal:
                        continue
                    event = {"event": "end", "content": "", "stop_reason": "cancelled", "task_id": task_id}
                if terminal and event.get("event") == "end" and event.get("stop_reason") == "cancelled":
                    continue  # the stop is already told
                if event.get("event") in ("end", "suspended", "error"):
                    terminal = True
                yield event
        except Exception as e:
            if is_conversation_access_denied(e):
                raise ConversationAccessDenied(str(e)) from e
            if is_cancellation(e):
                # A stopped turn is not a failure.
                logger.info("chat_turn_cancelled", task_id=task_id, agent_id=agent_id)
                if not terminal:
                    yield {"event": "end", "content": "", "stop_reason": "cancelled", "task_id": task_id}
                return
            raise

        # Surface ADR-0029 command failures that completed without a stream error event
        # (e.g. an unknown agent, or ConversationAccessDenied before turn hooks emit).
        if turn_task.done() and not terminal:
            command_result = turn_task.result()
            failed = envelope_error(command_result)
            if failed is not None:
                error_type, msg = failed
                if is_conversation_access_denied(msg):
                    raise ConversationAccessDenied(msg)
                yield turn_error_event(
                    f"{error_type}: {msg}" if error_type else msg, task_id=task_id, agent_id=agent_id
                )
    
    async def _initialize_observers(self, stack=None):
        """Initialize observers with event bus for distributed architecture."""
        try:
            from ..workers.event_observer_manager import register_event_observer
            # Import all observers from consolidated eventing package
            from ..workers import (
                PerformanceObserver,
                WorkerObserver, CommandRoutingObserver, DistributedExecutionObserver
            )

            # === CORE OBSERVERS (adapted for distributed) ===

            # Performance observer - enhanced for distributed monitoring
            performance_observer = PerformanceObserver()
            register_event_observer(performance_observer)
            self.observers.append(performance_observer)
            
            # === DISTRIBUTED-SPECIFIC OBSERVERS ===
            
            # Worker health and performance observer
            worker_observer = WorkerObserver()
            register_event_observer(worker_observer)
            self.observers.append(worker_observer)
            
            # Command routing and load balancing observer
            routing_observer = CommandRoutingObserver()
            register_event_observer(routing_observer)
            self.observers.append(routing_observer)
            
            # Distributed execution telemetry observer
            execution_observer = DistributedExecutionObserver()
            register_event_observer(execution_observer)
            self.observers.append(execution_observer)
            logger.debug("distributed_orchestrator_observers_initialized", observer_count=len(self.observers))
            
        except Exception as e:
            logger.warning("initialize_observers_failed", error=str(e), exc_info=True)
    
__all__ = ['DistributedOrchestrator']
